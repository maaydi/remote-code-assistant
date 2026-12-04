"""Provider-specific command construction."""

from __future__ import annotations

import re
import subprocess
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass

from remote_code_assistant.config import CopilotSettings
from remote_code_assistant.domain.enums import FusionTier
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.server.runtime import ExecutionRuntime


@dataclass(frozen=True)
class AgentStatus:
    """Result of :meth:`CodingAgent.check`: can the installed agent run jobs, and if not, why."""

    version: str | None = None
    missing_flags: tuple[str, ...] = ()
    reason: str | None = None

    @property
    def available(self) -> bool:
        return self.reason is None and not self.missing_flags


class CodingAgent(ABC):
    @property
    def requires_token(self) -> bool:
        return True

    @property
    def runtime_name(self) -> str | None:
        """``docker`` or ``host`` for agents that run through a runtime, else ``None``."""
        return None

    def check(self) -> AgentStatus:
        """Report availability without starting a job (used by ``/capabilities`` and ``/doctor``).

        The default asks :meth:`prepare` with a probe prompt; adapters that can say more override it.
        """
        try:
            version, _ = self.prepare("availability check", None)
        except ConfigurationError as exc:
            return AgentStatus(reason=str(exc))
        return AgentStatus(version=version)

    @abstractmethod
    def prepare(
        self, prompt: str, model: str | None, *, allow_all: bool = False, fusion_tier: FusionTier | None = None,
    ) -> tuple[str, list[str]]:
        """Check availability and return the version and execution arguments."""

    @abstractmethod
    def start(
        self, job_id: str, arguments: list[str], token: str, stop: threading.Event,
    ) -> subprocess.Popen[bytes]:
        pass

    @abstractmethod
    def cancel(self, job_id: str) -> None:
        pass

    @abstractmethod
    def finish(self, job_id: str) -> list[str]:
        pass


_COPILOT_FLAGS = (
    "--prompt", "--allow-tool", "--no-ask-user",
    "--disable-builtin-mcps", "--no-auto-update", "--secret-env-vars", "--stream",
)


class CopilotAgent(CodingAgent):
    def __init__(self, runtime: ExecutionRuntime, settings: CopilotSettings) -> None:
        self.runtime = runtime
        self.settings = settings

    @property
    def requires_token(self) -> bool:
        return self.runtime.requires_token

    @property
    def runtime_name(self) -> str | None:
        return self.settings.runtime

    def _inspect(
        self, model: str | None, *, allow_all: bool = False, fusion_tier: FusionTier | None = None,
    ) -> tuple[str, list[str]]:
        """The installed CLI's version and the required options its ``--help`` does not mention."""
        version, help_text = self.runtime.inspect()
        required = [
            *(flag for flag in _COPILOT_FLAGS if flag != "--allow-tool" or not allow_all),
            *(["--model"] if model else []),
            *(["--allow-all"] if allow_all else []),
            *(["--fusion-tier"] if fusion_tier is not None else []),
        ]
        missing = [flag for flag in required if not re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", help_text)]
        return version, missing

    def check(self) -> AgentStatus:
        try:
            version, missing = self._inspect(None)
        except ConfigurationError as exc:
            return AgentStatus(reason=str(exc))
        return AgentStatus(version=version, missing_flags=tuple(missing))

    def prepare(
        self, prompt: str, model: str | None, *, allow_all: bool = False, fusion_tier: FusionTier | None = None,
    ) -> tuple[str, list[str]]:
        version, missing = self._inspect(model, allow_all=allow_all, fusion_tier=fusion_tier)
        if missing:
            raise ConfigurationError("installed Copilot CLI lacks required options: " + ", ".join(missing))
        tools = [tool.strip() for tool in self.settings.allowed_tools.split(",") if tool.strip()]
        if not tools and not allow_all:
            raise ConfigurationError("Copilot tool allowlist is empty")
        arguments = [
            "--no-ask-user", "--disable-builtin-mcps",
            "--no-auto-update", "--secret-env-vars=COPILOT_GITHUB_TOKEN,GH_TOKEN,GITHUB_TOKEN",
            "--stream=on", f"--prompt={prompt}",
            *(["--allow-all"] if allow_all else [f"--allow-tool={tool}" for tool in tools]),
        ]
        if model:
            arguments.append(f"--model={model}")
        if fusion_tier is not None:
            arguments.append(f"--fusion-tier={fusion_tier}")
        return version, arguments

    def start(
        self, job_id: str, arguments: list[str], token: str, stop: threading.Event,
    ) -> subprocess.Popen[bytes]:
        return self.runtime.start(job_id, arguments, token, stop)

    def cancel(self, job_id: str) -> None:
        self.runtime.cancel(job_id)

    def finish(self, job_id: str) -> list[str]:
        return self.runtime.finish(job_id)
