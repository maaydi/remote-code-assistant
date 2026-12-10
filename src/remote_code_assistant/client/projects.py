"""Which of the server's projects a client session works on, and which local clone belongs to it (R5, 3.4).

A server exposes one or several projects. The client keeps a mapping from project name to local clone in its
own configuration::

    [projects.my-api]
    local_path = "C:/dev/my-api"

A pull applies a project's remote changes to a local working tree, so the two must never be mixed up: a project
without a mapping is only used when the user asked for it explicitly (``--use NAME``) from inside its clone, and
switching projects inside a session (``/use``) requires a mapping.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path

from remote_code_assistant.config import Settings
from remote_code_assistant.domain.exceptions import ConfigurationError, RcaError
from remote_code_assistant.git import cmd as gitcmd


def local_mappings(settings: Settings) -> dict[str, Path]:
    """``{project name: local clone}`` from the client's ``[projects.<name>] local_path`` entries."""
    return {
        name: entry.local_path.expanduser()
        for name, entry in settings.projects.items() if entry.local_path is not None
    }


def _root(path: Path) -> Path:
    """The Git working tree containing ``path`` (``path`` itself when it is not one), as a comparable path."""
    try:
        path = gitcmd.repo_root(path)
    except RcaError:
        pass
    return Path(os.path.normcase(str(path.expanduser().resolve())))


def no_mapping_message(name: str) -> str:
    return (
        f"no local mapping for project {name!r}; add it to your client configuration:\n"
        f'  [projects.{name}]\n  local_path = "<path of your local clone>"'
    )


def choose_project(
    available: Sequence[str], *, use: str | None, mappings: Mapping[str, Path], here: Path,
) -> tuple[str, Path]:
    """The project to work on and its local clone.

    ``available`` are the names the server offers this token, ``use`` is an explicit choice (``--use``),
    ``mappings`` the client's ``local_path`` entries and ``here`` the clone given with ``--project`` (or the
    current directory). Raises :class:`ConfigurationError` when there is no unambiguous answer.
    """
    names = ", ".join(available)
    if not available:
        raise ConfigurationError("the server exposes no project to this token")
    if use is not None:
        if use not in available:
            raise ConfigurationError(f"unknown project {use!r}; the server exposes: {names}")
        return use, mappings.get(use, here)
    if len(available) == 1:
        return available[0], mappings.get(available[0], here)
    clone = _root(here)
    matches = [name for name in available if name in mappings and _root(mappings[name]) == clone]
    if len(matches) == 1:
        return matches[0], mappings[matches[0]]
    if matches:
        raise ConfigurationError(
            f"several projects map to this clone ({', '.join(matches)}); choose one with --use NAME"
        )
    raise ConfigurationError(
        f"the server exposes {len(available)} projects ({names}) and none is mapped to this clone ({here}). "
        "Choose one with --use NAME, or map this clone in your client configuration:\n"
        f'  [projects.{available[0]}]\n  local_path = "{here}"'
    )
