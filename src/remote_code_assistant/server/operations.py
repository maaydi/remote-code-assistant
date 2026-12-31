"""Wires the operational features of the server: token file, audit log, durable jobs, notifications."""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass, field
from pathlib import Path

from remote_code_assistant.config import Settings
from remote_code_assistant.config.paths import default_state_dir, state_home
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.security.tokens import TokenStore
from remote_code_assistant.server.audit import AuditLog
from remote_code_assistant.server.notify import Notifier
from remote_code_assistant.server.projects import ProjectSpec
from remote_code_assistant.server.store import JobStore


@dataclass
class Operations:
    tokens: TokenStore
    audit: AuditLog | None
    rate_limit_per_minute: int
    # The folder holding the audit log (and, for a single in-process project, its job history).
    state_dir: Path | None
    settings: Settings = field(default_factory=Settings, repr=False)
    # The folder nothing of the server's own may live in: the projects root, or the single project.
    served: Path | None = None
    single: bool = False
    # Job history and completion notices are per project, keyed by the project's name; made on first use.
    stores: dict[str, JobStore] = field(default_factory=dict)
    notifiers: dict[str, Notifier] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def store(self) -> JobStore | None:
        """The job store of a single-project server (``None`` with several projects: ask by name)."""
        return next(iter(self.stores.values())) if len(self.stores) == 1 else None

    def store_for(self, spec: ProjectSpec) -> JobStore | None:
        """The job history of a project, or ``None`` when jobs are not persisted."""
        if self.state_dir is None or not self.settings.server.persist:
            return None
        with self._lock:
            found = self.stores.get(spec.name)
            if found is not None and not self.single and found.directory != self._project_state_dir(spec):
                found = None  # a folder of the same name came back as another repository
            if found is None:
                directory = self._project_state_dir(spec)
                if self.served is not None:
                    _outside(directory, self.served, "the state directory")
                found = JobStore(directory, retention_days=self.settings.server.retention_days, max_jobs=_max_jobs(
                    self.settings
                ))
                self.stores[spec.name] = found
            return found

    def notifier_for(self, name: str) -> Notifier | None:
        """Who to tell that a job of ``name`` finished, or ``None`` when no notification is configured."""
        with self._lock:
            if name not in self.notifiers:
                notifier = Notifier(self.settings.notifications, name)
                if not notifier.enabled:
                    return None
                self.notifiers[name] = notifier
            return self.notifiers[name]

    def _project_state_dir(self, spec: ProjectSpec) -> Path:
        """Where one project keeps its job history.

        Single in-process project: the state folder itself (the pre-3.4 layout). Otherwise
        ``<state_dir>/projects/<name>`` when the administrator chose a state directory, else the project's own
        default folder, which is where a 4.x single-project server kept it: the history survives the upgrade.
        """
        assert self.state_dir is not None
        if self.single:
            return self.state_dir
        if self.settings.server.state_dir is not None:
            return self.state_dir / "projects" / spec.name
        return default_state_dir(spec.root).expanduser().resolve()


def _outside(path: Path, served: Path, what: str) -> None:
    if path.expanduser().resolve().is_relative_to(served.resolve()):
        raise ConfigurationError(f"{what} must be outside the served projects ({served})")


def _max_jobs(settings: Settings) -> int:
    return max((agent.max_jobs for agent in settings.agents if agent.enabled), default=1000)


def _server_state_dir(projects_root: Path) -> Path:
    """Default home of the audit log of a server: one folder per projects root."""
    digest = hashlib.sha256(str(projects_root.resolve()).encode("utf-8")).hexdigest()[:10]
    return state_home() / "remote-code-assistant" / f"server-{digest}"


def resolve_state_dir(settings: Settings, served: Path, *, single: bool = False) -> Path | None:
    """The folder for the audit log (and a single project's jobs), or ``None`` when nothing is persisted.

    ``served`` is the projects root, or with ``single`` the one project served in-process. The folder must be
    outside it.
    """
    server = settings.server
    if not (server.persist or server.audit_log):
        return None
    default = default_state_dir(served) if single else _server_state_dir(served)
    directory = (server.state_dir or default).expanduser().resolve()
    _outside(directory, served, "the state directory")
    return directory


def _build(settings: Settings, served: Path, legacy_token: str | None, *, single: bool) -> Operations:
    server = settings.server
    tokens_file = settings.security.tokens_file
    if tokens_file is not None:
        _outside(tokens_file, served, "the token file")
    tokens = TokenStore(legacy_token, tokens_file.expanduser() if tokens_file else None)
    state = resolve_state_dir(settings, served, single=single)
    audit = AuditLog(state / "audit.jsonl") if state and server.audit_log else None
    return Operations(
        tokens=tokens, audit=audit, rate_limit_per_minute=server.rate_limit_per_minute, state_dir=state,
        settings=settings, served=served, single=single,
    )


def build_server_operations(settings: Settings, projects_root: Path, legacy_token: str | None) -> Operations:
    """Operations of ``rca server``: projects are discovered in ``projects_root``, their stores made on first use."""
    return _build(settings, projects_root, legacy_token, single=False)


def build_operations(settings: Settings, project: Path, legacy_token: str | None) -> Operations:
    """Operations for one project served on its own (in-process use), in the pre-5.0 state layout."""
    operations = _build(settings, project, legacy_token, single=True)
    operations.store_for(ProjectSpec(project.name, project))
    return operations
