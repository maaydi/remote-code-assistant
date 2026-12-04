"""Committing a fixed set of paths; shared by the server's ``/checkpoint`` and the client's local ``/commit``.

Never pushes. Hooks run exactly as they do for the user unless the caller explicitly asks for ``no_verify``.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from remote_code_assistant.domain.exceptions import ConfigurationError, GitCommandError
from remote_code_assistant.git import cmd as gitcmd

_AUTHOR = re.compile(r"([^<>\r\n]*[^<>\s])\s*<([^<>\s]+)>")


def _nul(paths: list[str]) -> bytes:
    return b"".join(path.encode("utf-8") + b"\0" for path in paths)


def author_identity(author: str | None) -> list[str]:
    """``git -c`` options that set the commit identity from ``"Name <email>"``; empty without an author."""
    if author is None:
        return []
    match = _AUTHOR.fullmatch(author.strip())
    if not match:
        raise ConfigurationError('author must look like "Name <email>"')
    return ["-c", f"user.name={match[1].strip()}", "-c", f"user.email={match[2]}"]


def commit_paths(
    root: Path, paths: list[str], message: str, identity: list[str], *, where: str, no_verify: bool = False
) -> str:
    """Stage exactly ``paths`` (additions, edits and removals) and commit only them; returns the new commit id.

    ``where`` names the machine in the "identity not configured" hint, for example ``"the server"``.
    ``no_verify`` skips the pre-commit and commit-msg hooks (``git commit --no-verify``).
    """
    verify = ["--no-verify"] if no_verify else []
    paths = sorted(set(paths))
    present = [path for path in paths if os.path.lexists(root / path)]
    removed = [path for path in paths if path not in present]
    options = ("--pathspec-from-file=-", "--pathspec-file-nul")
    index = Path(gitcmd.run_git(root, "rev-parse", "--git-path", "index").decode().strip())
    index = (root / index).resolve()
    original_index = index.read_bytes() if index.exists() else None
    temporary_index: Path | None = None
    try:
        if removed:
            gitcmd.run_git(root, "rm", "-q", "--cached", "--ignore-unmatch", *options, input=_nul(removed))
        if present:
            gitcmd.run_git(root, "add", "--all", *options, input=_nul(present))
        gitcmd.run_git(root, *identity, "commit", "--quiet", "--only", *verify, "-m", message, *options, input=_nul(paths))
    except BaseException as exc:
        try:
            if original_index is None:
                index.unlink(missing_ok=True)
            else:
                with tempfile.NamedTemporaryFile(dir=index.parent, delete=False) as stream:
                    stream.write(original_index)
                    temporary_index = Path(stream.name)
                os.replace(temporary_index, index)
                temporary_index = None
        except OSError as restore_error:
            raise GitCommandError(
                ["commit"], 1, f"{exc}; failed to restore the original Git index: {restore_error}"
            ) from restore_error
        finally:
            if temporary_index is not None:
                temporary_index.unlink(missing_ok=True)
        if isinstance(exc, GitCommandError) and (
            "tell me who you are" in exc.stderr or "empty ident" in exc.stderr
        ):
            raise ConfigurationError(
                f'Git identity is not configured on {where}; use --author "Name <email>"'
            ) from exc
        raise
    commit = gitcmd.head_commit(root)
    if commit is None:
        raise GitCommandError(["commit"], 1, "commit was not created")
    return commit
