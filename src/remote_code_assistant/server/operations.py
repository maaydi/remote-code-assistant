"""Wires the operational features of the server: token file, audit log, durable jobs, notifications."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from remote_code_assistant.config import Settings
from remote_code_assistant.config.paths import default_state_dir
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.security.tokens import TokenStore
from remote_code_assistant.server.audit import AuditLog
from remote_code_assistant.server.notify import Notifier
from remote_code_assistant.server.store import JobStore


@dataclass
class Operations:
    tokens: TokenStore
    audit: AuditLog | None
    store: JobStore | None
    notifier: Notifier | None
    rate_limit_per_minute: int
    state_dir: Path | None


def _outside(path: Path, project: Path, what: str) -> None:
    if path.expanduser().resolve().is_relative_to(project.resolve()):
        raise ConfigurationError(f"{what} must be outside the served project ({project})")


def resolve_state_dir(settings: Settings, project: Path) -> Path | None:
    """The folder for jobs and the audit log, or ``None`` when neither is wanted."""
    server = settings.server
    if not (server.persist or server.audit_log):
        return None
    directory = (server.state_dir or default_state_dir(project)).expanduser().resolve()
    _outside(directory, project, "the state directory")
    return directory


def build_operations(settings: Settings, project: Path, legacy_token: str | None) -> Operations:
    server = settings.server
    tokens_file = settings.security.tokens_file
    if tokens_file is not None:
        _outside(tokens_file, project, "the token file")
    tokens = TokenStore(legacy_token, tokens_file.expanduser() if tokens_file else None)

    state = resolve_state_dir(settings, project)
    audit = AuditLog(state / "audit.jsonl") if state and server.audit_log else None
    store = (
        JobStore(state, retention_days=server.retention_days, max_jobs=settings.copilot.max_jobs)
        if state and server.persist else None
    )
    notifier = Notifier(settings.notifications, project.name)
    return Operations(
        tokens=tokens, audit=audit, store=store, notifier=notifier if notifier.enabled else None,
        rate_limit_per_minute=server.rate_limit_per_minute, state_dir=state,
    )
