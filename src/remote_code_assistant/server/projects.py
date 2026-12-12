"""The projects one server exposes (R5, 3.4): which repositories, and how a request names one of them.

A project is a name, a Git repository and everything that belongs to that repository on the server: its
snapshot service, its job manager (so its own job history, its own "one job at a time" rule) and its agent
runtime. Nothing is shared between projects except the process, the tokens and ``execution.max_concurrent_jobs``.

Clients only ever see names, never paths.
"""

from __future__ import annotations

import os
from collections.abc import Collection, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from remote_code_assistant.config import AgentConfig, Settings
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.server.jobs import JobManager
from remote_code_assistant.sync.snapshot_service import SnapshotService


class ProjectRequiredError(ValueError):
    """The request names no project, and the server exposes more than one."""


class UnknownProjectError(LookupError):
    """No project of that name is exposed by this server."""


class ProjectAccessError(PermissionError):
    """The project exists, but the token used is not allowed to see it."""


@dataclass(frozen=True)
class ProjectSpec:
    """A project as configured: its public name and the Git working tree it serves."""

    name: str
    root: Path


@dataclass
class ProjectRuntime:
    """A running project. ``jobs`` is ``None`` when agent execution is disabled."""

    name: str
    service: SnapshotService
    jobs: JobManager | None = None
    settings: AgentConfig = field(default_factory=lambda: AgentConfig(name="copilot", enabled=False))
    agent_configs: tuple[AgentConfig, ...] = field(default_factory=tuple)

    @property
    def root(self) -> Path:
        return self.service.root


class ProjectRegistry:
    """The projects of a server, in configuration order."""

    def __init__(self, runtimes: Iterable[ProjectRuntime]) -> None:
        self._runtimes: dict[str, ProjectRuntime] = {}
        for runtime in runtimes:
            if runtime.name in self._runtimes:
                raise ConfigurationError(f"project {runtime.name!r} is listed twice")
            self._runtimes[runtime.name] = runtime
        if not self._runtimes:
            raise ConfigurationError("a server needs at least one project")

    def __len__(self) -> int:
        return len(self._runtimes)

    def __iter__(self) -> Iterator[ProjectRuntime]:
        return iter(self._runtimes.values())

    def names(self, allowed: Collection[str] | None = None) -> list[str]:
        """Project names, limited to ``allowed`` (``None``: all of them)."""
        return [name for name in self._runtimes if allowed is None or name in allowed]

    def resolve(self, name: str | None, allowed: Collection[str] | None = None) -> ProjectRuntime:
        """The project a request asks for.

        ``name`` may be omitted only when the server has a single project. Raises
        :class:`ProjectRequiredError`, :class:`UnknownProjectError` or :class:`ProjectAccessError`.
        """
        if name is None:
            if len(self._runtimes) > 1:
                raise ProjectRequiredError(
                    f"this server exposes {len(self._runtimes)} projects ({', '.join(self._runtimes)}); "
                    "name one with the 'project' parameter"
                )
            runtime = next(iter(self._runtimes.values()))
        else:
            found = self._runtimes.get(name)
            if found is None:
                raise UnknownProjectError(f"unknown project: {name}")
            runtime = found
        if allowed is not None and runtime.name not in allowed:
            raise ProjectAccessError(f"this token has no access to project {runtime.name!r}")
        return runtime

    def shutdown(self) -> None:
        """Stop every project's running job (in parallel: each waits for its agent to exit)."""
        managers = [runtime.jobs for runtime in self if runtime.jobs is not None]
        if len(managers) <= 1:
            for manager in managers:
                manager.shutdown()
            return
        with ThreadPoolExecutor(max_workers=len(managers), thread_name_prefix="rca-shutdown") as pool:
            for future in [pool.submit(manager.shutdown) for manager in managers]:
                future.result()


# ------------------------------------------------------------------ from configuration
def _same(a: Path, b: Path) -> bool:
    return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))


def _inside(inner: Path, outer: Path) -> bool:
    return Path(os.path.normcase(str(inner.resolve()))).is_relative_to(Path(os.path.normcase(str(outer.resolve()))))


def _check_distinct(specs: list[ProjectSpec]) -> None:
    """Two projects may not be the same repository, nor one inside the other (a snapshot would leak across)."""
    for index, first in enumerate(specs):
        for second in specs[index + 1:]:
            if _same(first.root, second.root):
                raise ConfigurationError(f"projects {first.name!r} and {second.name!r} are the same repository")
            if _inside(first.root, second.root) or _inside(second.root, first.root):
                raise ConfigurationError(
                    f"projects {first.name!r} and {second.name!r} overlap: one repository is inside the other"
                )
    folded: dict[str, str] = {}
    for spec in specs:
        other = folded.setdefault(spec.name.casefold(), spec.name)
        if other != spec.name:
            raise ConfigurationError(f"project names {other!r} and {spec.name!r} differ only in letter case")


def resolve_specs(settings: Settings) -> list[ProjectSpec]:
    """The projects this server serves, with their repositories verified.

    ``[projects.<name>] path`` entries (``enabled = false`` skips one) define a multi-project server.
    Without any, ``[server].project`` (or the current directory) is the single project, named after its folder.
    An entry that has no ``path`` is a *client* mapping (``local_path``) and is not the server's business.
    """
    server = settings.server
    entries = {name: entry for name, entry in settings.projects.items() if entry.path is not None}
    if not entries:
        root = gitcmd.repo_root(server.project or Path.cwd())
        return [ProjectSpec(root.name, root)]
    if server.project is not None:
        raise ConfigurationError(
            "configure either [server].project (one project) or [projects.<name>] entries, not both; "
            "[server].project is the shorthand for a single [projects.<name>] entry"
        )
    specs = [
        ProjectSpec(name, gitcmd.repo_root(entry.path.expanduser()))
        for name, entry in entries.items() if entry.enabled and entry.path is not None
    ]
    if not specs:
        raise ConfigurationError("every [projects.<name>] entry is disabled (enabled = false); nothing to serve")
    _check_distinct(specs)
    return specs
