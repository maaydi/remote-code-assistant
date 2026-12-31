"""The projects one server exposes, and how a request names one of them.

A project is a name, a Git repository and everything that belongs to that repository on the server: its
snapshot service, its job manager (its own job history, its own "one job at a time" rule) and its agent runtime.
Nothing is shared between projects except the process, the tokens and ``execution.max_concurrent_jobs``.

``rca server`` serves :class:`FolderProjects`: every Git repository directly inside ``[server].projects_root``,
named after its folder, discovered while the server runs. :class:`ProjectRegistry` is a fixed set of projects for
embedding the API in-process (tests, tools).

Clients only ever see names, never paths. A name from a request is validated and then looked up among the
discovered projects; it is never joined to a path.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import stat
import threading
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from remote_code_assistant.config import AgentConfig, is_project_name
from remote_code_assistant.domain.exceptions import ConfigurationError, RcaError
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.server.jobs import JobManager
from remote_code_assistant.sync.snapshot_service import SnapshotService

log = logging.getLogger(__name__)

_FINISHED = frozenset({"completed", "failed", "cancelled", "timeout"})


class ProjectRequiredError(ValueError):
    """The request names no project, and the server cannot choose one for it."""


class InvalidProjectNameError(ValueError):
    """The requested name can never be a project (bad characters, too long, reserved)."""


class UnknownProjectError(LookupError):
    """No project of that name is exposed by this server (to this token)."""

    def __init__(self, name: str) -> None:
        super().__init__(f'no project with name "{name}"')
        self.name = name


class ProjectAccessError(PermissionError):
    """The project exists, but the token used is not allowed to see it.

    The HTTP API answers it exactly like :class:`UnknownProjectError`, so a limited token cannot learn which
    other projects exist.
    """

    def __init__(self, name: str) -> None:
        super().__init__(f"this token has no access to project {name!r}")
        self.name = name


@dataclass(frozen=True)
class ProjectSpec:
    """A project as discovered: its public name and the Git working tree it serves."""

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
    default_agent: str | None = None

    @property
    def root(self) -> Path:
        return self.service.root

    @property
    def busy(self) -> bool:
        """Whether one of its jobs is still running."""
        return self.jobs is not None and any(job.status not in _FINISHED for job in self.jobs.list())


def _shutdown(runtimes: Sequence[ProjectRuntime]) -> None:
    """Stop every running job (in parallel: each waits for its agent to exit)."""
    managers = [runtime.jobs for runtime in runtimes if runtime.jobs is not None]
    if len(managers) <= 1:
        for manager in managers:
            manager.shutdown()
        return
    with ThreadPoolExecutor(max_workers=len(managers), thread_name_prefix="rca-shutdown") as pool:
        for future in [pool.submit(manager.shutdown) for manager in managers]:
            future.result()


class ProjectCatalog:
    """What the API needs from a set of projects."""

    def names(self, allowed: Collection[str] | None = None, *, refresh: bool = False) -> list[str]:
        """Project names, limited to ``allowed`` (``None``: all of them)."""
        raise NotImplementedError

    def resolve(self, name: str | None, allowed: Collection[str] | None = None) -> ProjectRuntime:
        """The project a request asks for. Raises :class:`ProjectRequiredError`,
        :class:`InvalidProjectNameError`, :class:`UnknownProjectError` or :class:`ProjectAccessError`."""
        raise NotImplementedError

    def runtimes(self) -> list[ProjectRuntime]:
        """The projects that are running now (built), for shutdown."""
        raise NotImplementedError

    def shutdown(self) -> None:
        _shutdown(self.runtimes())


class ProjectRegistry(ProjectCatalog):
    """A fixed set of projects, in the given order (in-process use and tests).

    With a single project, a request may leave the name out.
    """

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

    def names(self, allowed: Collection[str] | None = None, *, refresh: bool = False) -> list[str]:
        return [name for name in self._runtimes if allowed is None or name in allowed]

    def runtimes(self) -> list[ProjectRuntime]:
        return list(self._runtimes.values())

    def resolve(self, name: str | None, allowed: Collection[str] | None = None) -> ProjectRuntime:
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
                raise UnknownProjectError(name)
            runtime = found
        if allowed is not None and runtime.name not in allowed:
            raise ProjectAccessError(runtime.name)
        return runtime


# ------------------------------------------------------------------ discovery
def _is_link(path: str) -> bool:
    """A symlink or a Windows junction: never followed, so nothing outside the projects root is served."""
    if os.path.islink(path):
        return True
    try:
        info = os.lstat(path)
    except OSError:
        return True  # cannot tell: treat it as unsafe
    # Windows (Python 3.11 has no os.path.isjunction): a junction is a mount-point reparse point. Other reparse
    # points (OneDrive placeholders, deduplicated files) are ordinary folders.
    mount_point = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)
    return mount_point is not None and getattr(info, "st_reparse_tag", 0) == mount_point


def _excluded(name: str, patterns: Sequence[str]) -> bool:
    folded = name.casefold()
    return any(fnmatch.fnmatchcase(folded, pattern.casefold()) for pattern in patterns)


def discover(root: Path, exclude: Sequence[str] = ()) -> list[ProjectSpec]:
    """The projects in ``root``: its direct child folders that are Git working trees, sorted by name.

    Skipped: hidden folders, names that cannot be a project name, folders matching ``exclude``, symlinks and
    junctions, folders without ``.git``, and names that differ only in letter case (both are skipped: guessing
    which one a client means could pull one project's changes into another's clone).
    """
    base = root.resolve()
    found: dict[str, ProjectSpec] = {}
    try:
        entries = sorted(os.scandir(base), key=lambda entry: entry.name)
    except OSError as exc:
        log.error("cannot list the projects root %s: %s", base, exc)
        return []
    for entry in entries:
        name = entry.name
        if name.startswith(".") or _excluded(name, exclude):
            continue
        if not is_project_name(name):
            log.debug("not serving %r: not a valid project name", name)
            continue
        if _is_link(entry.path):
            log.debug("not serving %r: links are never followed", name)
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        marker = Path(entry.path) / ".git"
        if not (marker.is_dir() or marker.is_file()):
            continue
        found[name] = ProjectSpec(name, base / name)
    by_case: dict[str, list[str]] = {}
    for name in found:
        by_case.setdefault(name.casefold(), []).append(name)
    for names in by_case.values():
        if len(names) > 1:
            log.warning("not serving %s: their names differ only in letter case", ", ".join(names))
            for name in names:
                del found[name]
    return list(found.values())


def verify_project(spec: ProjectSpec) -> None:
    """Raise :class:`ConfigurationError` unless ``spec.root`` is itself the top of a Git working tree."""
    try:
        top = gitcmd.repo_root(spec.root)
    except RcaError as exc:
        raise ConfigurationError(f"project {spec.name!r} is not a usable Git working tree: {exc}") from exc
    if os.path.normcase(str(top)) != os.path.normcase(str(spec.root.resolve())):
        raise ConfigurationError(f"project {spec.name!r} is inside another Git working tree, not its own")


class FolderProjects(ProjectCatalog):
    """Every Git repository directly inside ``root``; rescanned while the server runs.

    ``build`` makes the runtime of a project the first time a request uses it. A scan is reused for ``ttl``
    seconds; a request for a name that is not in it rescans (at most every ``min_rescan`` seconds), so a fresh
    clone is served at once without letting unknown names turn into a disk scan per request.

    When a folder disappears, requests for it fail at once; a job still running in it finishes first, and its
    runtime is dropped afterwards.
    """

    def __init__(
        self,
        root: Path,
        build: Callable[[ProjectSpec], ProjectRuntime],
        *,
        exclude: Sequence[str] = (),
        ttl: float = 5.0,
        min_rescan: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not root.is_dir():
            raise ConfigurationError(f"projects_root is not a directory: {root}")
        self.root = root.resolve()
        self.exclude = tuple(exclude)
        self._build = build
        self._ttl = ttl
        self._min_rescan = min_rescan
        self._clock = clock
        self._lock = threading.RLock()
        self._specs: dict[str, ProjectSpec] = {}
        self._scanned_at: float | None = None
        self._runtimes: dict[str, ProjectRuntime] = {}

    # --------------------------------------------------------------- scanning
    def _scan(self) -> None:
        specs = {spec.name: spec for spec in discover(self.root, self.exclude)}
        with self._lock:
            self._specs = specs
            self._scanned_at = self._clock()
            for name, runtime in list(self._runtimes.items()):
                spec = specs.get(name)
                if (spec is None or spec.root != runtime.root) and not runtime.busy:
                    del self._runtimes[name]

    def _fresh(self, *, refresh: bool = False, at_most_every: float | None = None) -> None:
        age = None if self._scanned_at is None else self._clock() - self._scanned_at
        limit = self._ttl if at_most_every is None else at_most_every
        if refresh or age is None or age >= limit:
            self._scan()

    def specs(self, *, refresh: bool = False) -> list[ProjectSpec]:
        self._fresh(refresh=refresh)
        return list(self._specs.values())

    # --------------------------------------------------------------- catalog
    def names(self, allowed: Collection[str] | None = None, *, refresh: bool = False) -> list[str]:
        return [spec.name for spec in self.specs(refresh=refresh) if allowed is None or spec.name in allowed]

    def runtimes(self) -> list[ProjectRuntime]:
        with self._lock:
            return list(self._runtimes.values())

    def resolve(self, name: str | None, allowed: Collection[str] | None = None) -> ProjectRuntime:
        if name is None:
            raise ProjectRequiredError(
                "no project selected: name one with the 'project' parameter (GET /api/v1/projects lists them)"
            )
        if not is_project_name(name):
            raise InvalidProjectNameError("invalid project name")
        if allowed is not None and name not in allowed:
            raise ProjectAccessError(name)
        self._fresh()
        spec = self._specs.get(name)
        if spec is None:
            self._fresh(at_most_every=self._min_rescan)  # maybe it was just cloned
            spec = self._specs.get(name)
        if spec is None:
            raise UnknownProjectError(name)
        with self._lock:
            runtime = self._runtimes.get(name)
            if runtime is not None and runtime.root == spec.root:
                return runtime
            try:
                verify_project(spec)
            except ConfigurationError as exc:
                log.warning("%s", exc)
                raise UnknownProjectError(name) from exc
            runtime = self._build(spec)
            self._runtimes[name] = runtime
            return runtime
