"""Unified diffs of file contents, shared by the server (HEAD vs snapshot) and the client (local vs snapshot)."""

from __future__ import annotations

import difflib
import re

BINARY_NOTICE = "Binary files differ"
_SNIFF_BYTES = 8192


def within(path: str, selector: str) -> bool:
    """True when ``path`` is the file ``selector`` or lies inside the directory ``selector`` (both '/'-separated)."""
    return path == selector or path.startswith(selector + "/")


def clean_selector(text: str | None) -> str:
    """A user-typed path filter as a snapshot-relative '/'-separated name ('' selects everything)."""
    selector = (text or "").strip().replace("\\", "/")
    while selector.startswith("./"):
        selector = selector[2:]
    return selector.strip("/")


def is_binary(data: bytes) -> bool:
    return b"\0" in data[:_SNIFF_BYTES]


def _lines(data: bytes) -> list[str] | None:
    """Text lines with line endings normalised, or None when the content is not UTF-8 text."""
    if is_binary(data):
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    # CRLF vs LF is how two machines usually differ; it is not a change worth showing.
    return text.replace("\r\n", "\n").splitlines(keepends=True)


def unified_diff(
    old_path: str, new_path: str, old: bytes | None, new: bytes | None, *, old_label: str = "", new_label: str = "",
) -> tuple[bool, str]:
    """``(binary, diff text)`` going from ``old`` to ``new``; ``None`` means the file does not exist.

    The text is empty when the two sides are equal (line endings aside).
    """
    old_lines = [] if old is None else _lines(old)
    new_lines = [] if new is None else _lines(new)
    if old_lines is None or new_lines is None:
        return True, "" if old == new else BINARY_NOTICE
    from_name = "/dev/null" if old is None else f"a/{old_path}{old_label}"
    to_name = "/dev/null" if new is None else f"b/{new_path}{new_label}"
    body = []
    for line in difflib.unified_diff(old_lines, new_lines, from_name, to_name):
        # A file without a final newline would glue the next diff line onto this one.
        body.append(line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n")
    return False, "".join(body)


def _patch_lines(data: bytes) -> list[str] | None:
    """Lines exactly as Git counts them (only ``\\n`` ends one, a ``\\r`` stays), or None for non-text content."""
    if is_binary(data):
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return re.findall(r"[^\n]*\n|[^\n]+", text)


def patch_name_is_safe(path: str) -> bool:
    """Whether Git can read the name unquoted in a patch header."""
    return not any(c in path for c in '"\\') and all(c >= " " and c != "\x7f" for c in path)


def git_patch(
    old_path: str, new_path: str, old: bytes | None, new: bytes | None, *, old_mode: str, new_mode: str,
) -> str | None:
    """A ``git apply``-able patch turning ``old`` into ``new`` (``None``: the file does not exist there).

    Unlike :func:`unified_diff` this keeps line endings, because applying it must reproduce the bytes.
    Returns None for content a text patch cannot carry (binary or not UTF-8) and "" when nothing differs.
    """
    old_lines = [] if old is None else _patch_lines(old)
    new_lines = [] if new is None else _patch_lines(new)
    if old_lines is None or new_lines is None:
        return None
    header = [f"diff --git a/{old_path} b/{new_path}\n"]
    if old is None:
        header.append(f"new file mode {new_mode}\n")
    elif new is None:
        header.append(f"deleted file mode {old_mode}\n")
    else:
        if old_mode != new_mode:
            header += [f"old mode {old_mode}\n", f"new mode {new_mode}\n"]
        if old_path != new_path:
            header += [f"rename from {old_path}\n", f"rename to {new_path}\n"]
    body: list[str] = []
    from_name = "/dev/null" if old is None else f"a/{old_path}"
    to_name = "/dev/null" if new is None else f"b/{new_path}"
    for line in difflib.unified_diff(old_lines, new_lines, from_name, to_name):
        body.append(line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n")
    if len(header) == 1 and not body:
        return ""
    return "".join(header + body)
