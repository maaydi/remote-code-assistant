"""Prompt templates: ``[prompts]`` entries such as ``implement = "Implement Task {task} ..."``."""

from __future__ import annotations

import re
from collections.abc import Mapping
from string import Formatter

NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
MAX_LENGTH = 12000  # the longest prompt the server accepts


def placeholders(text: str) -> list[str]:
    """The ``{name}`` fields of a template, in order of first use. ``{{`` and ``}}`` are literal braces."""
    names: list[str] = []
    try:
        parts = list(Formatter().parse(text))
    except ValueError as exc:
        raise ValueError(f"invalid template ({exc}); write a literal brace as {{{{ or }}}}") from exc
    for _, field, spec, conversion in parts:
        if field is None:
            continue
        if not _FIELD.fullmatch(field) or spec or conversion:
            raise ValueError(f"only plain {{name}} placeholders are allowed, found {{{field}}}")
        if field not in names:
            names.append(field)
    return names


def validate_templates(templates: Mapping[str, str]) -> None:
    """Raise ``ValueError`` naming the first bad template."""
    for name, text in templates.items():
        if not NAME.fullmatch(name):
            raise ValueError(f"[prompts] name {name!r} must start with a letter and use letters, digits, - or _")
        if not text.strip():
            raise ValueError(f"[prompts] {name} is empty")
        if len(text) > MAX_LENGTH:
            raise ValueError(f"[prompts] {name} is longer than {MAX_LENGTH} characters")
        try:
            placeholders(text)
        except ValueError as exc:
            raise ValueError(f"[prompts] {name}: {exc}") from exc


def render(text: str, values: Mapping[str, str]) -> str:
    return text.format_map(values)
