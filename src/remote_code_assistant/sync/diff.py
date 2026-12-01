"""Unified diffs of file contents, shared by the server (HEAD vs snapshot) and the client (local vs snapshot)."""

from __future__ import annotations

import difflib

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
