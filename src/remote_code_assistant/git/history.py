"""Export and inspect a bounded, linear range of committed Git history."""

from pathlib import Path
from tempfile import TemporaryDirectory

from remote_code_assistant.domain.exceptions import ConfigurationError, RcaError
from remote_code_assistant.git import cmd as gitcmd

MAX_IMPORT_COMMITS = 100
MAX_BUNDLE_BYTES = 32 * 1024 * 1024
BUNDLE_MEDIA_TYPE = "application/x-git-bundle"


class BundleTooLargeError(RcaError):
    pass


def linear_commits(root: Path, tip: str, count: int) -> tuple[list[str], str | None]:
    """Return the requested IDs oldest first, and the original parent of the oldest commit."""
    rows = [
        line.split()
        for line in gitcmd.run_git(
            root, "--no-replace-objects", "rev-list", "--first-parent", "--parents", f"--max-count={count}", tip, "--",
        ).decode("ascii").splitlines()
    ]
    if len(rows) != count:
        raise ConfigurationError(f"requested {count} commits, but only {len(rows)} are available")
    if any(len(row) > 2 for row in rows):
        raise ConfigurationError("the requested range contains a merge commit; choose a linear range")
    return [row[0] for row in reversed(rows)], rows[-1][1] if len(rows[-1]) == 2 else None


def bundle_head(root: Path, bundle: Path) -> str:
    heads = gitcmd.run_git(root, "bundle", "list-heads", str(bundle)).split()
    if len(heads) != 2 or heads[1] != b"HEAD":
        raise ConfigurationError("expected a Git bundle containing only the server's HEAD")
    return heads[0].decode("ascii")


def export_bundle(root: Path, count: int) -> bytes:
    tip = gitcmd.head_commit(root)
    if tip is None:
        raise ConfigurationError("the server repository has no commits")
    if gitcmd.run_git(root, "rev-parse", "--is-shallow-repository").strip() == b"true":
        raise ConfigurationError("the server repository must not be a shallow clone")
    _, base = linear_commits(root, tip, count)
    with TemporaryDirectory(prefix="rca-commits-", dir=gitcmd.git_dir(root)) as directory:
        bundle = Path(directory) / "commits.bundle"
        exclude = [f"^{base}"] if base is not None else []
        gitcmd.run_git(root, "--no-replace-objects", "bundle", "create", str(bundle), "HEAD", *exclude, "--")
        if bundle_head(root, bundle) != tip:
            raise ConfigurationError("the server's HEAD moved during export; retry the import")
        if bundle.stat().st_size > MAX_BUNDLE_BYTES:
            raise BundleTooLargeError(f"commit bundle exceeds {MAX_BUNDLE_BYTES:,} bytes; try fewer commits")
        return bundle.read_bytes()
