"""Wires the operational features of the server: token file, audit log, durable jobs, notifications."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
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
    # The folder holding the audit log (and, for a single project, its job history).
    state_dir: Path | None
    # Job history and completion notices are per project, keyed by the project's name.
    stores: dict[str, JobStore] = field(default_factory=dict)
    notifiers: dict[str, Notifier] = field(default_factory=dict)

    @property
    def store(self) -> JobStore | None:
        """The job store of a single-project server (``None`` with several projects: ask by name)."""
        return next(iter(self.stores.values())) if len(self.stores) == 1 else None


def _outside(path: Path, project: Path, what: str) -> None:
    if path.expanduser().resolve().is_relative_to(project.resolve()):
        raise ConfigurationError(f"{what} must be outside the served project ({project})")


def _specs(projects: Path | Sequence[ProjectSpec]) -> list[ProjectSpec]:
    if isinstance(projects, Path):
        return [ProjectSpec(projects.name, projects)]
    return list(projects)


def _server_state_dir(specs: list[ProjectSpec]) -> Path:
    """Default home of the audit log of a server with several projects: one folder per set of projects."""
    key = "\n".join(sorted(str(spec.root.resolve()) for spec in specs))
    return state_home() / "remote-code-assistant" / f"server-{hashlib.sha256(key.encode('utf-8')).hexdigest()[:10]}"


def resolve_state_dir(settings: Settings, projects: Path | Sequence[ProjectSpec]) -> Path | None:
    """The folder for the audit log (and a single project's jobs), or ``None`` when nothing is persisted.

    One project: ``state_dir`` or the per-project default, exactly as before 3.4. Several projects: ``state_dir``
    or a per-server default, with each project's jobs below it (see :func:`_project_state_dir`).
    """
    server = settings.server
    if not (server.persist or server.audit_log):
        return None
    specs = _specs(projects)
    default = default_state_dir(specs[0].root) if len(specs) == 1 else _server_state_dir(specs)
    directory = (server.state_dir or default).expanduser().resolve()
    for spec in specs:
        _outside(directory, spec.root, "the state directory")
    return directory


def _project_state_dir(settings: Settings, spec: ProjectSpec, base: Path, *, single: bool) -> Path:
    """Where one project keeps its job history.

    Single project: ``base`` itself (the pre-3.4 layout). Several: ``<state_dir>/projects/<name>`` when the
    administrator chose a state directory, else the project's own default folder, so a project keeps its
    history when it moves between a one-project and a several-project server.
    """
    if single:
        return base
    if settings.server.state_dir is not None:
        return base / "projects" / spec.name
    return default_state_dir(spec.root).expanduser().resolve()


def build_operations(
    settings: Settings, projects: Path | Sequence[ProjectSpec], legacy_token: str | None,
) -> Operations:
    server = settings.server
    specs = _specs(projects)
    tokens_file = settings.security.tokens_file
    if tokens_file is not None:
        for spec in specs:
            _outside(tokens_file, spec.root, "the token file")
    tokens = TokenStore(legacy_token, tokens_file.expanduser() if tokens_file else None)

    state = resolve_state_dir(settings, specs)
    audit = AuditLog(state / "audit.jsonl") if state and server.audit_log else None
    stores: dict[str, JobStore] = {}
    # Get max_jobs from enabled agents, fallback to a reasonable default for Copilot
    max_jobs = max(
        (agent.max_jobs for agent in settings.agents if agent.enabled),
        default=1000,  # Copilot's typical default value
    )
    if state and server.persist:
        for spec in specs:
            directory = _project_state_dir(settings, spec, state, single=len(specs) == 1)
            for other in specs:
                _outside(directory, other.root, "the state directory")
            stores[spec.name] = JobStore(
                directory, retention_days=server.retention_days, max_jobs=max_jobs,
            )
    notifiers = {spec.name: Notifier(settings.notifications, spec.name) for spec in specs}
    return Operations(
        tokens=tokens, audit=audit, rate_limit_per_minute=server.rate_limit_per_minute, state_dir=state,
        stores=stores, notifiers={name: n for name, n in notifiers.items() if n.enabled},
    )
