"""What this server can do right now: the data behind ``GET /api/v1/capabilities``.

Asking an agent whether it is usable runs its CLI (``copilot --version`` and ``--help``, through Docker by
default), which takes seconds. The answer is therefore cached for a short time; ``refresh=True`` bypasses the
cache so ``/doctor`` sees a fix the moment it has been made.

The response never carries paths or secrets: the free-text reason an agent gives is scrubbed first.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from remote_code_assistant.config import AgentConfig
from remote_code_assistant.domain.models import API_VERSION
from remote_code_assistant.models import AgentCapability, CapabilitiesResponse, LimitsInfo
from remote_code_assistant.server.agents import AgentStatus, missing_token_message, resolve_default_agent
from remote_code_assistant.server.jobs import JobManager, JobSlots

COPILOT = "copilot"
TOKEN_VARIABLE = "COPILOT_GITHUB_TOKEN"
CACHE_SECONDS = 30.0
_MAX_REASON = 300


def _short_version(text: str | None) -> str | None:
    """``1.0.114`` from a CLI's ``--version`` output, which may run over several lines.

    Copilot prints ``GitHub Copilot CLI 1.0.114.`` followed by an update notice. Without a version number the
    first line is kept as it is.
    """
    lines = (text or "").strip().splitlines()
    if not lines:
        return None
    number = re.search(r"\d+(?:\.\d+)+", lines[0])
    return number.group(0) if number else lines[0].strip()[:60]


class CapabilityService:
    def __init__(
        self,
        *,
        root: Path,
        version: str,
        name: str | None = None,
        started_at: datetime,
        tls: bool,
        jobs: Any | None,
        agent_config: AgentConfig,
        agents: tuple[AgentConfig, ...] = (),
        default_agent: str | None = None,
        cache_seconds: float = CACHE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.root = root
        self.name = name or root.name  # the project's public name
        self.version = version
        self.started_at = started_at
        self.tls = tls
        self.jobs = jobs
        self.agent_config: AgentConfig = agent_config
        self.agent_configs: dict[str, AgentConfig] = {}
        for config in agents:
            if config.name not in self.agent_configs or config.enabled:
                self.agent_configs[config.name] = config
        self.default_agent = default_agent
        self.cache_seconds = cache_seconds
        self.clock = clock
        self._lock = threading.Lock()
        self._cached: dict[str, tuple[float, AgentCapability]] = {}

    def capabilities(self, *, refresh: bool = False) -> CapabilitiesResponse:
        names = list(self.agent_configs) or [COPILOT]
        enabled = [name for name in names if self._settings(name).enabled]
        default = resolve_default_agent(enabled, self.default_agent) if enabled else names[0]
        s = self._settings(default)
        slots = getattr(self.jobs, "slots", None)
        return CapabilitiesResponse(
            version=self.version,
            api_version=API_VERSION,
            project=self.name,
            default_agent=default,
            agents=[self.agent(name, refresh=refresh) for name in names],
            limits=LimitsInfo(
                timeout=s.timeout, max_timeout=s.max_timeout,
                max_output_bytes=s.max_output_bytes, max_jobs=s.max_jobs,
                max_concurrent_jobs=slots.limit if isinstance(slots, JobSlots) else 1,
            ),
            tls=self.tls,
            started_at=self.started_at,
            persistent_jobs=bool(getattr(self.jobs, "persistent", False)),
            retention_days=getattr(getattr(self.jobs, "store", None), "retention_days", None),
        )

    def copilot(self, *, refresh: bool = False) -> AgentCapability:
        return self.agent(COPILOT, refresh=refresh)

    def agent(self, name: str, *, refresh: bool = False) -> AgentCapability:
        with self._lock:  # one probe at a time; concurrent callers reuse its result
            cached = self._cached.get(name)
            if not refresh and cached and self.clock() - cached[0] < self.cache_seconds:
                return cached[1]
            result = self._probe(name)
            self._cached[name] = (self.clock(), result)
            return result

    # ------------------------------------------------------------------ internals
    def _settings(self, name: str) -> AgentConfig:
        config = self.agent_configs.get(name)
        return (config or self.agent_config).execution_settings()

    def _probe(self, name: str) -> AgentCapability:
        settings = self._settings(name)
        runtime = settings.runtime
        if not settings.enabled or (not self.agent_configs and self.jobs is None):
            return AgentCapability(
                name=name, enabled=False, available=False, runtime=runtime,
                reason=f"disabled in the server configuration ({name}.enabled = false)",
            )
        registry = getattr(self.jobs, "registry", None)
        agent = registry.get(name) if registry is not None else getattr(self.jobs, "agent", None)
        if agent is None:
            return AgentCapability(
                name=name, enabled=True, available=False, runtime=runtime, reason="no adapter is registered",
            )
        try:
            agent.invalidate_availability_cache()
            status = agent.is_available()
        except Exception as exc:  # a broken probe must not turn the diagnostics endpoint into a 500
            status = AgentStatus(reason=f"availability check failed ({type(exc).__name__})")
        reason = status.reason
        if status.missing_flags and not reason:
            reason = f"the installed {name} CLI lacks options this server needs"
        tokens = getattr(self.jobs, "agent_tokens", None)
        token = tokens.get(name) if tokens is not None else getattr(self.jobs, "token", None)
        if reason is None and agent.requires_token and not token:
            reason = missing_token_message(name, verb="set")
        version = status.version
        if version and isinstance(self.jobs, JobManager):
            version = self.jobs.redact(version)
        return AgentCapability(
            name=name, enabled=True, available=reason is None and not status.missing_flags,
            version=_short_version(version),
            runtime=runtime,
            missing_flags=list(status.missing_flags), reason=self._scrub(reason) if reason else None,
        )

    def _scrub(self, text: str) -> str:
        """Keep the diagnosis, drop the server's directory names and any job credential."""
        if isinstance(self.jobs, JobManager):
            text = self.jobs.redact(text)
        else:
            tokens = [getattr(self.jobs, "token", None), *getattr(self.jobs, "agent_tokens", {}).values()]
            for token in tokens:
                if token:
                    text = text.replace(token, "[REDACTED]")
        home = Path.home()
        for needle, placeholder in (
            (str(self.root), "<project>"), (self.root.as_posix(), "<project>"),
            (str(home), "~"), (home.as_posix(), "~"),
        ):
            text = re.sub(re.escape(needle), placeholder, text, flags=re.IGNORECASE)
        text = " ".join(text.split())
        return text if len(text) <= _MAX_REASON else text[: _MAX_REASON - 3] + "..."
