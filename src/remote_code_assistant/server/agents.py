"""Provider-specific command construction."""

from __future__ import annotations

import re
import subprocess
import threading
from abc import ABC, abstractmethod

from remote_code_assistant.config import CopilotSettings
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.server.runtime import ExecutionRuntime


class CodingAgent(ABC):
    @property
    def requires_token(self) -> bool:
        return True

    @abstractmethod
    def prepare(self, prompt: str, model: str | None) -> tuple[str, list[str]]:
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


class CopilotAgent(CodingAgent):
    def __init__(self, runtime: ExecutionRuntime, settings: CopilotSettings) -> None:
        self.runtime = runtime
        self.settings = settings

    @property
    def requires_token(self) -> bool:
        return self.runtime.requires_token

    def prepare(self, prompt: str, model: str | None) -> tuple[str, list[str]]:
        version, help_text = self.runtime.inspect()
        required = [
            "--prompt", "--allow-tool", "--no-ask-user",
            "--disable-builtin-mcps", "--no-auto-update", "--secret-env-vars", "--stream",
        ]
        if model:
            required.append("--model")
        missing = [flag for flag in required if not re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", help_text)]
        if missing:
            raise ConfigurationError("installed Copilot CLI lacks required options: " + ", ".join(missing))
        tools = [tool.strip() for tool in self.settings.allowed_tools.split(",") if tool.strip()]
        if not tools:
            raise ConfigurationError("Copilot tool allowlist is empty")
        arguments = [
            "--no-ask-user", "--disable-builtin-mcps",
            "--no-auto-update", "--secret-env-vars=COPILOT_GITHUB_TOKEN,GH_TOKEN,GITHUB_TOKEN",
            "--stream=on", f"--prompt={prompt}",
            *(f"--allow-tool={tool}" for tool in tools),
        ]
        if model:
            arguments.append(f"--model={model}")
        return version, arguments

    def start(
        self, job_id: str, arguments: list[str], token: str, stop: threading.Event,
    ) -> subprocess.Popen[bytes]:
        return self.runtime.start(job_id, arguments, token, stop)

    def cancel(self, job_id: str) -> None:
        self.runtime.cancel(job_id)

    def finish(self, job_id: str) -> list[str]:
        return self.runtime.finish(job_id)
