"""Replay server commits with Git without changing RCA's uncommitted-change workflow."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from remote_code_assistant.domain.exceptions import EXIT_CONFLICTS, ConfigurationError, GitCommandError, RcaError
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.git.history import bundle_head, linear_commits

_OPERATIONS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge", "sequencer")


class CommitImportConflict(RcaError):
    exit_code = EXIT_CONFLICTS


@dataclass(frozen=True)
class ImportTarget:
    branch: str
    head: str


def import_target(root: Path) -> ImportTarget:
    branch, head = gitcmd.current_branch(root), gitcmd.head_commit(root)
    if not branch or not head:
        raise ConfigurationError("import requires a checked-out local branch with an existing commit")
    directory = gitcmd.git_dir(root)
    if any((directory / name).exists() for name in _OPERATIONS):
        raise ConfigurationError("finish or abort the Git operation already in progress before importing commits")
    if gitcmd.run_git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all"):
        raise ConfigurationError("local working tree and index must be clean; commit or stash your changes first")
    return ImportTarget(branch, head)


def _protect_ignored_files(root: Path, commits: list[str]) -> None:
    ignored = gitcmd.run_git(root, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    if not ignored:
        return
    changed = gitcmd.run_git(
        root, "--no-replace-objects", "diff-tree", "--stdin", "--root", "--no-commit-id",
        "--no-renames", "--name-only", "-r", "-z", input=("\n".join(commits) + "\n").encode("ascii"),
    )
    ignore_case = gitcmd.run_git(root, "config", "--bool", "--get", "core.ignoreCase", check=False).strip() == b"true"

    def paths(data: bytes) -> set[PurePosixPath]:
        names = data.decode("utf-8", "surrogateescape")
        return {PurePosixPath(name) for name in (names.casefold() if ignore_case else names).split("\0") if name}

    ignored_paths, changed_paths = paths(ignored), paths(changed)
    # A file can also be overwritten by a directory/file replacement at an ancestor or descendant.
    if (
        ignored_paths & changed_paths
        or any(parent in changed_paths for path in ignored_paths for parent in path.parents)
        or any(parent in ignored_paths for path in changed_paths for parent in path.parents)
    ):
        raise ConfigurationError("the import would touch ignored local files; move those files before importing")


def replay_bundle(root: Path, target: ImportTarget, source: str, data: bytes, count: int) -> None:
    if import_target(root) != target:
        raise ConfigurationError("the local branch or HEAD changed; retry the import")
    # Retain the source history so the next import can use its original commit as a bundle prerequisite.
    ref = f"refs/rca/imports/{sha256(source.encode()).hexdigest()}"
    try:
        with TemporaryDirectory(prefix="rca-commits-") as temporary:
            bundle = Path(temporary) / "commits.bundle"
            bundle.write_bytes(data)
            tip = bundle_head(root, bundle)
            try:
                gitcmd.run_git(root, "--no-replace-objects", "bundle", "verify", str(bundle))
            except GitCommandError as exc:
                raise ConfigurationError(
                    f"cannot verify the commit bundle: {exc.stderr}\n"
                    "If an original parent commit is missing, request a larger range that reaches your shared history."
                ) from exc
            gitcmd.run_git(
                root, "--no-replace-objects", "-c", "fetch.fsckObjects=true", "fetch",
                "--no-tags", "--no-prune", "--no-recurse-submodules", "--no-write-fetch-head", str(bundle), f"+HEAD:{ref}",
            )
    except OSError as exc:
        raise RcaError(f"could not store the temporary Git bundle: {exc}") from exc
    commits, _ = linear_commits(root, tip, count)
    if import_target(root) != target:
        raise ConfigurationError("the local branch or HEAD changed; retry the import")
    _protect_ignored_files(root, commits)
    try:
        gitcmd.run_git(
            root, "--no-replace-objects", "cherry-pick", "--allow-empty", "--allow-empty-message",
            "--cleanup=verbatim", "--", *commits,
        )
    except GitCommandError as exc:
        directory = gitcmd.git_dir(root)
        if (directory / "CHERRY_PICK_HEAD").exists() or (directory / "sequencer").is_dir():
            raise CommitImportConflict(
                f"Git stopped the import. {exc.stderr}\n"
                "From the local clone, resolve and stage the files, then run `git cherry-pick --continue`, "
                "or run `git cherry-pick --abort` to undo this import."
            ) from exc
        raise
