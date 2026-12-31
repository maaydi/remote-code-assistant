"""Which of the server's projects a client works on, and where its local clone is.

The server is the source of truth for which projects exist. On this machine, the clone of project ``NAME`` is
always ``<projects_root>/NAME``: there is no per-project mapping. ``projects_root`` comes from
``[client].projects_root``; unset, it is the folder containing the clone you are in (or the current directory).

A command line that runs one command (``rca pull``) works on the project whose folder you are in. A session
starts there too, or with no project, and switches with ``/use NAME``.
"""

from __future__ import annotations

import os
from collections.abc import Collection
from pathlib import Path

from remote_code_assistant.config import Settings
from remote_code_assistant.domain.exceptions import ConfigurationError, RcaError
from remote_code_assistant.git import cmd as gitcmd

NO_PROJECT = "no project selected; /ls lists the server's projects and /use NAME switches to one"
NO_PROJECT_HERE = (
    "no project selected: run this command from inside a project's clone (<projects_root>/NAME), "
    "or start a session (rca) and switch with /use NAME"
)


def _comparable(path: Path) -> Path:
    return Path(os.path.normcase(str(path.expanduser().resolve())))


def default_projects_root(here: Path) -> Path:
    """The parent of the Git clone ``here`` is in, otherwise ``here`` itself."""
    try:
        return gitcmd.repo_root(here).parent
    except RcaError:
        return here.expanduser().resolve()


def projects_root(settings: Settings, here: Path | None = None) -> Path:
    """This machine's projects folder: ``[client].projects_root``, or the default for ``here`` (the cwd)."""
    configured = settings.client.projects_root
    if configured is not None:
        return configured.expanduser().resolve()
    return default_projects_root(here or Path.cwd())


def folder_name(root: Path, here: Path) -> str | None:
    """``NAME`` when ``here`` is ``<root>/NAME`` or inside it (as spelled on disk), else ``None``."""
    try:
        relative = _comparable(here).relative_to(_comparable(root))
    except ValueError:
        return None
    if not relative.parts:
        return None
    on_disk = here.expanduser().resolve().parts
    return on_disk[len(on_disk) - len(relative.parts)]


def project_from_folder(root: Path, here: Path, available: Collection[str]) -> str | None:
    """The project whose clone contains ``here`` (``<root>/NAME/...``), if the server offers ``NAME``."""
    name = folder_name(root, here)
    if name is None:
        return None
    if name in available:
        return name
    # Case-insensitive disks (Windows): a folder spelled differently is still that project, if unambiguous.
    matches = [candidate for candidate in available if os.path.normcase(candidate) == os.path.normcase(name)]
    return matches[0] if len(matches) == 1 else None


def check_local_clone(path: Path, name: str) -> Path:
    """``path`` if it is a Git working tree of its own, else a :class:`ConfigurationError` saying what to do.

    Nothing more is checked: the clone need not share history with the server's project, and what a pull does
    to it is the user's call (``/import-commits`` aligns commits).
    """
    if not path.is_dir():
        raise ConfigurationError(
            f"project {name!r} has no local clone yet: expected it at {path}; clone or copy it there first"
        )
    try:
        top = gitcmd.repo_root(path)
    except RcaError as exc:
        raise ConfigurationError(f"{path} (project {name!r}) is not a Git working tree; run git init there") from exc
    if _comparable(top) != _comparable(path):
        raise ConfigurationError(
            f"{path} (project {name!r}) is not a Git working tree of its own: it is inside {top}; run git init there"
        )
    return path
