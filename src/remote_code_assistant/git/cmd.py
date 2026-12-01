"""Thin, safe wrapper around the Git CLI shared by the server and the client.

All commands run with:
* ``--no-optional-locks`` so read-only inspection never rewrites the index,
* ``--literal-pathspecs`` so file names containing glob characters are not expanded,
* ``core.quotepath=off`` and NUL-separated output wherever paths are returned.
"""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from remote_code_assistant.domain.enums import MODE_EXECUTABLE, MODE_REGULAR, MODE_SYMLINK
from remote_code_assistant.domain.exceptions import GitCommandError, NotAGitRepositoryError

_BASE_ARGS = ["git", "--no-optional-locks", "--literal-pathspecs", "-c", "core.quotepath=off"]
IS_WINDOWS = os.name == "nt"


def run_git(cwd: Path | str, *args: str, input: bytes | None = None, check: bool = True) -> bytes:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
    try:
        proc = subprocess.run(
            [*_BASE_ARGS, *args],
            cwd=str(cwd),
            input=input,
            capture_output=True,
            env=env,
            check=False,
        )
    except FileNotFoundError as exc:
        raise GitCommandError(list(args), 127, "git executable not found in PATH") from exc
    if check and proc.returncode != 0:
        raise GitCommandError(list(args), proc.returncode, proc.stderr.decode("utf-8", "replace"))
    return proc.stdout


def repo_root(path: Path | str) -> Path:
    path = Path(path).expanduser()
    if not path.is_dir():
        raise NotAGitRepositoryError(f"project directory does not exist: {path}")
    try:
        out = run_git(path, "rev-parse", "--show-toplevel")
    except GitCommandError as exc:
        raise NotAGitRepositoryError(f"{path} is not inside a Git working tree") from exc
    return Path(out.decode("utf-8").strip()).resolve()


def git_dir(root: Path) -> Path:
    return Path(run_git(root, "rev-parse", "--absolute-git-dir").decode("utf-8").strip())


def head_commit(root: Path) -> str | None:
    out = run_git(root, "rev-parse", "--verify", "-q", "HEAD^{commit}", check=False)
    return out.decode().strip() or None


def current_branch(root: Path) -> str | None:
    out = run_git(root, "symbolic-ref", "--short", "-q", "HEAD", check=False)
    return out.decode("utf-8", "replace").strip() or None


def object_format(root: Path) -> str:
    out = run_git(root, "rev-parse", "--show-object-format", check=False).decode().strip()
    return out or "sha1"


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    oid: str


def head_tree(root: Path) -> dict[str, TreeEntry]:
    """Map every path at HEAD to its mode and blob id (empty for unborn branches)."""
    if head_commit(root) is None:
        return {}
    out = run_git(root, "ls-tree", "-r", "-z", "--full-tree", "HEAD")
    entries: dict[str, TreeEntry] = {}
    for record in out.split(b"\0"):
        if not record:
            continue
        meta, _, raw_path = record.partition(b"\t")
        mode, _type, oid = meta.decode().split(" ")
        entries[raw_path.decode("utf-8", "surrogateescape")] = TreeEntry(mode, oid)
    return entries


def read_blob(root: Path, oid: str) -> bytes | None:
    """Content of a blob in the repository, or None when it is not there."""
    if not oid or not all(c in "0123456789abcdef" for c in oid):
        return None
    out = run_git(root, "cat-file", "blob", oid, check=False)
    return out if out or oid == blob_oid(b"", object_format(root)) else None


def blob_oid(data: bytes, fmt: str = "sha1") -> str:
    """Compute the Git blob id of raw bytes (no filters applied)."""
    h = hashlib.new("sha256" if fmt == "sha256" else "sha1")
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


def worktree_mode(st: os.stat_result, fallback: str | None = None) -> str:
    """Git mode of a working-tree file from its lstat() result."""
    if stat.S_ISLNK(st.st_mode):
        return MODE_SYMLINK
    if IS_WINDOWS:
        # Windows has no executable bit: keep whatever Git already tracks.
        return fallback if fallback in (MODE_REGULAR, MODE_EXECUTABLE) else MODE_REGULAR
    return MODE_EXECUTABLE if st.st_mode & stat.S_IXUSR else MODE_REGULAR


def hash_worktree_files(root: Path, rel_paths: list[str]) -> dict[str, str]:
    """Git blob ids of regular working-tree files, *with* Git filters applied.

    Using Git (rather than hashing raw bytes) makes ids comparable across
    machines with different ``core.autocrlf`` / ``.gitattributes`` settings.
    Symbolic links are hashed from their target, like Git does.
    """
    result: dict[str, str] = {}
    fmt = object_format(root)
    batch: list[str] = []
    for rel in rel_paths:
        full = root / rel
        if full.is_symlink():
            result[rel] = blob_oid(os.fsencode(os.readlink(full)), fmt)
        elif "\n" in rel:
            result[rel] = run_git(root, "hash-object", "--", rel).decode().strip()
        else:
            batch.append(rel)
    if batch:
        payload = "".join(f"{p}\n" for p in batch).encode("utf-8")
        oids = run_git(root, "hash-object", "--stdin-paths", input=payload).decode().split()
        if len(oids) != len(batch):
            raise GitCommandError(["hash-object", "--stdin-paths"], 0, "unexpected output length")
        result.update(zip(batch, oids, strict=True))
    return result
