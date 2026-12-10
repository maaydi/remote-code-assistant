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

from remote_code_assistant.config import CopilotSettings
from remote_code_assistant.domain.models import API_VERSION
from remote_code_assistant.models import AgentCapability, CapabilitiesResponse, LimitsInfo
from remote_code_assistant.server.agents import AgentStatus
from remote_code_assistant.server.jobs import JobSlots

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
        settings: CopilotSettings,
        cache_seconds: float = CACHE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.root = root
        self.name = name or root.name  # the project's public name
        self.version = version
        self.started_at = started_at
        self.tls = tls
        self.jobs = jobs
        self.settings = settings
        self.cache_seconds = cache_seconds
        self.clock = clock
        self._lock = threading.Lock()
        self._cached: tuple[float, AgentCapability] | None = None

    def capabilities(self, *, refresh: bool = False) -> CapabilitiesResponse:
        s = self.settings
        slots = getattr(self.jobs, "slots", None)
        return CapabilitiesResponse(
            version=self.version,
            api_version=API_VERSION,
            project=self.name,
            default_agent=COPILOT,
            agents=[self.copilot(refresh=refresh)],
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
        with self._lock:  # one probe at a time; concurrent callers reuse its result
            if not refresh and self._cached and self.clock() - self._cached[0] < self.cache_seconds:
                return self._cached[1]
            result = self._probe()
            self._cached = (self.clock(), result)
            return result

    # ------------------------------------------------------------------ internals
    def _probe(self) -> AgentCapability:
        runtime = self.settings.runtime
        if self.jobs is None or not self.settings.enabled:
            return AgentCapability(
                name=COPILOT, enabled=False, available=False, runtime=runtime,
                reason="disabled in the server configuration (copilot.enabled = false)",
            )
        agent = getattr(self.jobs, "agent", None)
        if agent is None:
            return AgentCapability(
                name=COPILOT, enabled=True, available=False, runtime=runtime, reason="no agent is configured",
            )
        try:
            status = agent.check()
        except Exception as exc:  # a broken probe must not turn the diagnostics endpoint into a 500
            status = AgentStatus(reason=f"availability check failed ({type(exc).__name__})")
        reason = status.reason
        if status.missing_flags and not reason:
            reason = "the installed Copilot CLI lacks options this server needs"
        if reason is None and agent.requires_token and not getattr(self.jobs, "token", None):
            reason = f"{TOKEN_VARIABLE} is not set on the server"
        return AgentCapability(
            name=COPILOT, enabled=True, available=reason is None, version=_short_version(status.version),
            runtime=runtime,
            missing_flags=list(status.missing_flags), reason=self._scrub(reason) if reason else None,
        )

    def _scrub(self, text: str) -> str:
        """Keep the diagnosis, drop the server's directory names and any job credential."""
        home = Path.home()
        for needle, placeholder in (
            (str(self.root), "<project>"), (self.root.as_posix(), "<project>"),
            (str(home), "~"), (home.as_posix(), "~"),
        ):
            text = re.sub(re.escape(needle), placeholder, text, flags=re.IGNORECASE)
        token = getattr(self.jobs, "token", None)
        if token:
            text = text.replace(token, "[REDACTED]")
        text = " ".join(text.split())
        return text if len(text) <= _MAX_REASON else text[: _MAX_REASON - 3] + "..."
