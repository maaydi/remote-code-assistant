"""Validation of untrusted relative paths received from the server."""

from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath

from remote_code_assistant.domain.exceptions import PathValidationError, SymlinkTraversalError

IS_WINDOWS = os.name == "nt"
_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.IGNORECASE)
_WINDOWS_INVALID_CHARS = set('<>:"|?*') | {chr(c) for c in range(32)}


def validate_relative_path(path: str, *, windows: bool = IS_WINDOWS) -> PurePosixPath:
    """Validate a '/'-separated path relative to the repository root.

    Rejects absolute paths, drive letters, ``..``/``.`` segments, empty
    segments, backslashes, NUL bytes, anything inside ``.git`` and – on
    Windows – names the OS cannot represent safely.
    """
    if not path or not isinstance(path, str):
        raise PathValidationError("empty path")
    if "\0" in path:
        raise PathValidationError(f"path contains NUL byte: {path!r}")
    if "\\" in path:
        raise PathValidationError(f"path contains a backslash: {path!r}")
    if path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        raise PathValidationError(f"absolute path rejected: {path!r}")
    parts = path.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise PathValidationError(f"path traversal or empty segment rejected: {path!r}")
        if part.lower() == ".git" or (windows and part.rstrip(" .").lower() == ".git"):
            raise PathValidationError(f"writing inside .git is forbidden: {path!r}")
        if windows:
            if set(part) & _WINDOWS_INVALID_CHARS:
                raise PathValidationError(f"path contains characters invalid on Windows: {path!r}")
            if part.endswith((" ", ".")) or _WINDOWS_RESERVED.match(part):
                raise PathValidationError(f"path uses a name reserved on Windows: {path!r}")
    return PurePosixPath(*parts)


def safe_join(root: Path, path: str) -> Path:
    """Return ``root/path`` after validating it cannot escape ``root``.

    Every existing *intermediate* directory is checked with ``lstat`` so a
    symbolic link planted in the local tree cannot redirect a write outside
    the project. The final component may itself be a symlink: the applier
    always replaces/unlinks the link and never writes through it.
    """
    rel = validate_relative_path(path)
    root = root.resolve()
    current = root
    for part in rel.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise SymlinkTraversalError(f"refusing to traverse symbolic link {current} for {path!r}")
        if current.exists() and not current.is_dir():
            break  # a file blocks the directory; reported later as an apply error
    target = root.joinpath(*rel.parts)
    if not Path(os.path.normpath(target)).is_relative_to(root):
        raise PathValidationError(f"path escapes project root: {path!r}")
    return target


def validate_symlink_target(root: Path, link_path: str, target: str) -> None:
    """Ensure a symlink received from the server stays inside the project."""
    if not target or "\0" in target or os.path.isabs(target) or re.match(r"^[A-Za-z]:", target):
        raise SymlinkTraversalError(f"symlink {link_path!r} has unsafe target {target!r}")
    root = root.resolve()
    link_parent = root.joinpath(*validate_relative_path(link_path).parts[:-1])
    resolved = Path(os.path.normpath(link_parent / target))
    if not resolved.is_relative_to(root):
        raise SymlinkTraversalError(f"symlink {link_path!r} points outside the project: {target!r}")
    rel_parts = resolved.relative_to(root).parts
    if rel_parts and rel_parts[0].lower() == ".git":
        raise SymlinkTraversalError(f"symlink {link_path!r} points into .git: {target!r}")
