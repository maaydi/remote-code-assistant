"""Terminal presentation: side tags, status colors, ``NO_COLOR`` and non-TTY handling.

Every line that reports a state change starts with the side it happened on, ``[remote]`` or
``[local]``. Colors come only from this module so that one rule decides when they appear:
never with ``NO_COLOR`` set and never when the output is not a terminal (click strips them).
"""

from __future__ import annotations

import os
import sys

import typer

REMOTE = "remote"
LOCAL = "local"

_TAGS = {REMOTE: typer.colors.CYAN, LOCAL: typer.colors.MAGENTA}


def _color() -> bool | None:
    """``False`` forces plain text; ``None`` lets click strip colors on non-terminals."""
    return False if os.environ.get("NO_COLOR") else None


def secho(
    message: str = "", *, fg: str | None = None, bold: bool = False, dim: bool = False,
    err: bool = False, nl: bool = True,
) -> None:
    typer.secho(message, fg=fg, bold=bold, dim=dim, err=err, nl=nl, color=_color())


def echo(message: str = "", *, err: bool = False, nl: bool = True) -> None:
    typer.echo(message, err=err, nl=nl, color=_color())


def tag(side: str) -> str:
    """The colored ``[remote]`` / ``[local]`` marker (plain text when colors are off)."""
    if _color() is False:
        return f"[{side}]"
    return typer.style(f"[{side}]", fg=_TAGS[side])


def say(side: str, message: str, *, fg: str | None = None, err: bool = False) -> None:
    """Print ``message`` preceded by its side tag. ``fg`` colors the message, not the tag."""
    typer.echo(f"{tag(side)} ", nl=False, err=err, color=_color())
    secho(message, fg=fg, err=err)


def ok(side: str, message: str) -> None:
    say(side, message, fg=typer.colors.GREEN)


def confirm(question: str) -> bool:
    """Ask a yes/no question that already names the side it acts on. Default is *no*."""
    return typer.confirm(question, default=False)


def separator() -> str:
    """The joiner between parts of a status line: a middle dot, or ASCII " - " if the console cannot show it."""
    try:
        "\u00b7".encode(getattr(sys.stdout, "encoding", None) or "ascii")
    except (UnicodeEncodeError, LookupError):
        return " - "
    return " \u00b7 "


_MARKS = {"ok": "✓", "warn": "!", "fail": "✗", "skip": "-"}
_PLAIN_MARKS = {"ok": "ok", "warn": "!!", "fail": "XX", "skip": "--"}
_MARK_COLORS = {"ok": typer.colors.GREEN, "warn": typer.colors.YELLOW, "fail": typer.colors.RED, "skip": None}


def status_mark(status: str) -> str:
    """The check/cross/bang for a diagnostic result, or two ASCII characters if the console cannot show them.

    All marks switch together so the columns they introduce stay aligned.
    """
    try:
        for mark in _MARKS.values():
            mark.encode(getattr(sys.stdout, "encoding", None) or "ascii")
    except (UnicodeEncodeError, LookupError):
        return _PLAIN_MARKS[status]
    return _MARKS[status]


def status_color(status: str) -> str | None:
    return _MARK_COLORS[status]
