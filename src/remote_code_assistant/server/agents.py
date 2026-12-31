"""Provider-specific command construction."""

from __future__ import annotations

import os
import re
import subprocess
import threading
import warnings
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

from remote_code_assistant.config import AgentConfig
from remote_code_assistant.domain.enums import FusionTier
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.server.runtime import ExecutionRuntime


@dataclass(frozen=True)
class AgentStatus:
    """Result of :meth:`CodingAgent.is_available`: can the installed agent run jobs, and if not, why."""

    version: str | None = None
    missing_flags: list[str] = field(default_factory=list)
    reason: str | None = None

    @property
    def available(self) -> bool:
        return self.reason is None and not self.missing_flags

    def is_available(self) -> bool:
        return self.available

    def __bool__(self) -> bool:
        return self.available


class CodingAgent(ABC):
    """Provider adapter contract for running and inspecting coding agents."""

    def __init__(self) -> None:
        self._is_available_cache: AgentStatus | None = None

    @property
    def requires_token(self) -> bool:
        return True

    @property
    def runtime_name(self) -> str | None:
        """``docker`` or ``host`` for agents that run through a runtime, else ``None``."""
        return None

    @property
    def name(self) -> str | None:
        """Stable provider name used by registries. Subclasses should override this."""
        return None

    def is_available(self) -> AgentStatus:
        """Check availability without running a prompt. Results are cached per adapter."""
        if getattr(self, "_is_available_cache", None) is None:
            # Preserve legacy subclasses that implemented only check()/prepare()/start().
            if type(self)._probe_agent_cli is CodingAgent._probe_agent_cli:
                if type(self).check is not CodingAgent.check:
                    self._is_available_cache = type(self).check(self)
                    return self._is_available_cache
                if type(self).prepare is not CodingAgent.prepare:
                    warnings.warn(
                        "Implement is_available(); legacy availability uses prepare()",
                        DeprecationWarning,
                        stacklevel=2,
                    )
                    try:
                        version, _ = self.prepare("availability check", None)
                    except ConfigurationError as exc:
                        self._is_available_cache = AgentStatus(reason=str(exc))
                    else:
                        self._is_available_cache = AgentStatus(version=version)
                    return self._is_available_cache
            self._is_available_cache = self._probe_agent_cli()
        assert self._is_available_cache is not None
        return self._is_available_cache

    def invalidate_availability_cache(self) -> None:
        self._is_available_cache = None

    def _probe_agent_cli(self) -> AgentStatus:
        raise NotImplementedError("subclasses must implement provider-specific CLI inspection")

    def check(self) -> AgentStatus:
        """Deprecated 3.4 compatibility alias for :meth:`is_available`."""
        warnings.warn(
            "CodingAgent.check() is deprecated; use is_available()",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.is_available()

    def prepare_arguments(
        self,
        prompt: str,
        model: str | None,
        *,
        allow_all: bool = False,
        fusion_tier: FusionTier | None = None,
    ) -> tuple[str, list[str]]:
        """Modern provider-specific prompt/option preparation."""
        warnings.warn(
            "Implement prepare_arguments(); prepare() is a legacy compatibility method",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.prepare(prompt, model, allow_all=allow_all, fusion_tier=fusion_tier)

    def prepare(
        self,
        prompt: str,
        model: str | None,
        *,
        allow_all: bool = False,
        fusion_tier: FusionTier | None = None,
    ) -> tuple[str, list[str]]:
        """Deprecated 3.4 compatibility alias for :meth:`prepare_arguments`."""
        warnings.warn(
            "CodingAgent.prepare() is deprecated; use prepare_arguments()",
            DeprecationWarning,
            stacklevel=2,
        )
        if type(self).prepare_arguments is not CodingAgent.prepare_arguments:
            return self.prepare_arguments(prompt, model, allow_all=allow_all, fusion_tier=fusion_tier)
        raise NotImplementedError("subclasses must implement provider-specific argument preparation")

    def execute(
        self,
        job_id: str,
        arguments: list[str],
        token: str,
        stop: threading.Event,
    ) -> subprocess.Popen[bytes]:
        """Start a job. The default forwards to the 3.4 start() method."""
        warnings.warn(
            "This agent is using legacy start(); implement execute()",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.start(job_id, arguments, token, stop)

    def start(
        self,
        job_id: str,
        arguments: list[str],
        token: str,
        stop: threading.Event,
    ) -> subprocess.Popen[bytes]:
        """Deprecated 3.4 compatibility alias for :meth:`execute`."""
        warnings.warn(
            "CodingAgent.start() is deprecated; use execute()",
            DeprecationWarning,
            stacklevel=2,
        )
        if type(self).execute is not CodingAgent.execute:
            return self.execute(job_id, arguments, token, stop)
        raise NotImplementedError("subclasses must implement provider-specific job execution")

    @abstractmethod
    def cancel(self, job_id: str) -> None:
        pass

    @abstractmethod
    def finish(self, job_id: str) -> list[str]:
        pass


_COPILOT_FLAGS = (
    "--prompt",
    "--allow-tool",
    "--no-ask-user",
    "--disable-builtin-mcps",
    "--no-auto-update",
    "--secret-env-vars",
    "--stream",
)


class CopilotAgent(CodingAgent):
    def __init__(self, runtime: ExecutionRuntime, settings: AgentConfig) -> None:
        super().__init__()
        self.runtime = runtime
        self.settings = settings

    @property
    def name(self) -> str:
        return "copilot"

    @property
    def requires_token(self) -> bool:
        return self.runtime.requires_token

    @property
    def runtime_name(self) -> str | None:
        return self.settings.runtime

    def _inspect(
        self,
        model: str | None,
        *,
        allow_all: bool = False,
        fusion_tier: FusionTier | None = None,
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

    def _probe_agent_cli(self) -> AgentStatus:
        try:
            version, missing = self._inspect(None, allow_all=self.settings.allowed_tools.strip() == "all")
        except ConfigurationError as exc:
            return AgentStatus(reason=str(exc))
        return AgentStatus(version=version, missing_flags=missing)

    def check(self) -> AgentStatus:
        """Deprecated compatibility alias for :meth:`is_available`."""
        warnings.warn(
            "CodingAgent.check() is deprecated; use is_available()",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.is_available()

    def prepare_arguments(
        self,
        prompt: str,
        model: str | None,
        *,
        allow_all: bool = False,
        fusion_tier: FusionTier | None = None,
    ) -> tuple[str, list[str]]:
        allow_all = allow_all or self.settings.allowed_tools.strip() == "all"
        version, missing = self._inspect(model, allow_all=allow_all, fusion_tier=fusion_tier)
        if missing:
            raise ConfigurationError("installed Copilot CLI lacks required options: " + ", ".join(missing))
        tools = [tool.strip() for tool in self.settings.allowed_tools.split(",") if tool.strip()]
        if not tools and not allow_all:
            raise ConfigurationError("Copilot tool allowlist is empty")
        arguments = [
            "--no-ask-user",
            "--disable-builtin-mcps",
            "--no-auto-update",
            "--secret-env-vars=COPILOT_GITHUB_TOKEN,GH_TOKEN,GITHUB_TOKEN",
            "--stream=on",
            f"--prompt={prompt}",
            *(["--allow-all"] if allow_all else [f"--allow-tool={tool}" for tool in tools]),
        ]
        if model:
            arguments.append(f"--model={model}")
        if fusion_tier is not None:
            arguments.append(f"--fusion-tier={fusion_tier}")
        return version, arguments

    def prepare(
        self,
        prompt: str,
        model: str | None,
        *,
        allow_all: bool = False,
        fusion_tier: FusionTier | None = None,
    ) -> tuple[str, list[str]]:
        """Deprecated compatibility alias for :meth:`prepare_arguments`."""
        warnings.warn(
            "CodingAgent.prepare() is deprecated; use prepare_arguments()",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.prepare_arguments(prompt, model, allow_all=allow_all, fusion_tier=fusion_tier)

    def execute(
        self,
        job_id: str,
        arguments: list[str],
        token: str,
        stop: threading.Event,
    ) -> subprocess.Popen[bytes]:
        return self.runtime.start(job_id, arguments, token, stop)

    def start(
        self,
        job_id: str,
        arguments: list[str],
        token: str,
        stop: threading.Event,
    ) -> subprocess.Popen[bytes]:
        """Deprecated compatibility alias for :meth:`execute`."""
        warnings.warn(
            "CodingAgent.start() is deprecated; use execute()",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.execute(job_id, arguments, token, stop)

    def cancel(self, job_id: str) -> None:
        self.runtime.cancel(job_id)

    def finish(self, job_id: str) -> list[str]:
        return self.runtime.finish(job_id)


_CLAUDE_FLAGS = (
    "--print",
    "--no-session-persistence",
    "--permission-prompts",
)


class ClaudeAgent(CodingAgent):
    def __init__(self, runtime: ExecutionRuntime, settings: AgentConfig) -> None:
        super().__init__()
        self.runtime = runtime
        self.settings = settings

    @property
    def name(self) -> str:
        return "claude"

    @property
    def requires_token(self) -> bool:
        return self.runtime.requires_token

    @property
    def runtime_name(self) -> str | None:
        return self.settings.runtime

    def _inspect(self, model: str | None, *, allow_all: bool = False) -> tuple[str, list[str]]:
        """The installed CLI's version and the required options its ``--help`` does not mention."""
        version, help_text = self.runtime.inspect()
        required = [
            *_CLAUDE_FLAGS,
            "--dangerously-skip-permissions" if allow_all else "--allowedTools",
            *(["--model"] if model else []),
        ]
        missing = [flag for flag in required if not re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", help_text)]
        return version, missing

    def _probe_agent_cli(self) -> AgentStatus:
        try:
            version, missing = self._inspect(None, allow_all=self.settings.allowed_tools.strip() == "all")
        except ConfigurationError as exc:
            return AgentStatus(reason=str(exc))
        return AgentStatus(version=version, missing_flags=missing)

    def prepare_arguments(
        self,
        prompt: str,
        model: str | None,
        *,
        allow_all: bool = False,
        fusion_tier: FusionTier | None = None,
    ) -> tuple[str, list[str]]:
        if fusion_tier is not None:
            raise ConfigurationError("--fusion-tier is only supported by the copilot agent")
        allow_all = allow_all or self.settings.allowed_tools.strip() == "all"
        version, missing = self._inspect(model, allow_all=allow_all)
        if missing:
            raise ConfigurationError("installed Claude CLI lacks required options: " + ", ".join(missing))
        tools = [tool.strip() for tool in self.settings.allowed_tools.split(",") if tool.strip()]
        if not tools and not allow_all:
            raise ConfigurationError("Claude tool allowlist is empty")
        arguments = [
            "--print",
            "--no-session-persistence",
            "--permission-prompts=none",
            *(["--dangerously-skip-permissions"] if allow_all else ["--allowedTools", ",".join(tools)]),
        ]
        if model:
            arguments.extend(["--model", model])
        arguments.extend(["--", prompt])
        return version, arguments

    def execute(
        self,
        job_id: str,
        arguments: list[str],
        token: str,
        stop: threading.Event,
    ) -> subprocess.Popen[bytes]:
        return self.runtime.start(job_id, arguments, token, stop)

    def cancel(self, job_id: str) -> None:
        self.runtime.cancel(job_id)

    def finish(self, job_id: str) -> list[str]:
        return self.runtime.finish(job_id)


class LegacyCodingAgent(CodingAgent):
    """Explicit adapter marker for 3.4.x-style implementations."""

    def prepare(
        self,
        prompt: str,
        model: str | None,
        *,
        allow_all: bool = False,
        fusion_tier: FusionTier | None = None,
    ) -> tuple[str, list[str]]:
        raise NotImplementedError


# Backward-compatible names for integrations that imported the planned names.
CodingAgentABC = CodingAgent
OldCodingAgent = LegacyCodingAgent


class AgentRegistry:
    """Thread-safe provider registry for multi-agent server startup."""

    def __init__(self) -> None:
        self._agents: dict[str, CodingAgent] = {}
        self._lock = threading.RLock()

    def register(self, instance: CodingAgent, *, name: str | None = None) -> str:
        name = name or instance.name
        if not name:
            name = instance.__class__.__name__.removesuffix("Agent").lower()
        AgentConfig(name=name)
        with self._lock:
            if name in self._agents:
                raise ConfigurationError(f"agent {name!r} is already registered")
            self._agents[name] = instance
        return name

    def get(self, name: str) -> CodingAgent | None:
        with self._lock:
            return self._agents.get(name)

    def list_agents(self) -> list[str]:
        with self._lock:
            return list(self._agents)

    def is_available(self, name: str) -> bool:
        instance = self.get(name)
        return instance is not None and bool(instance.is_available())


PROVIDER_TOKEN_VARS: dict[str, tuple[str, ...]] = {
    "copilot": ("COPILOT_GITHUB_TOKEN",),
    "claude": ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"),
}


def provider_token_vars(name: str, *, runtime: str | None = None) -> tuple[str, ...]:
    """Environment variables carrying credentials for ``name``, in precedence order."""
    variables = PROVIDER_TOKEN_VARS.get(name, (f"{name.upper()}_TOKEN",))
    if name == "copilot" and runtime == "host":
        return (*variables, "GH_TOKEN", "GITHUB_TOKEN")
    return variables


def resolve_agent_token(
    name: str, *, runtime: str | None = None, env: Mapping[str, str] | None = None,
) -> tuple[str | None, str]:
    """Return ``(token_value, env_var_name)`` for ``name`` from ``env``."""
    environ = os.environ if env is None else env
    candidates = provider_token_vars(name, runtime=runtime)
    for variable in candidates:
        value = environ.get(variable)
        if value:
            return value, variable
    return None, candidates[0]


def missing_token_message(name: str, *, verb: str = "set") -> str:
    """Human-readable diagnosis naming the expected server environment variable(s)."""
    candidates = PROVIDER_TOKEN_VARS.get(name, (f"{name.upper()}_TOKEN",))
    return f"{' or '.join(candidates)} is not {verb} on the server"


def resolve_default_agent(enabled_names: Iterable[str], preferred: str | None = None) -> str:
    """Choose the default agent: explicit preference if enabled, else copilot, else first enabled."""
    names = list(enabled_names)
    if preferred and preferred in names:
        return preferred
    if "copilot" in names:
        return "copilot"
    return names[0] if names else "copilot"


AgentFactory = Callable[[ExecutionRuntime, AgentConfig], CodingAgent]
_FACTORIES: dict[str, AgentFactory] = {
    "copilot": CopilotAgent,
    "claude": ClaudeAgent,
}


def register_agent_factory(name: str, factory: AgentFactory) -> None:
    """Register a provider before server startup."""
    if name in _FACTORIES:
        raise ConfigurationError(f"agent provider {name!r} is already registered")
    _FACTORIES[name] = factory


def create_agent_instance(
    config: AgentConfig,
    runtime: ExecutionRuntime | None = None,
    settings: AgentConfig | None = None,
) -> CodingAgent:
    """Create a provider adapter for an AgentConfig entry."""
    factory = _FACTORIES.get(config.name)
    if factory is None:
        raise ConfigurationError(f"Unknown agent type: {config.name}; register a provider adapter before startup")
    if runtime is None:
        raise ConfigurationError(f"{config.name} requires an ExecutionRuntime")
    effective_settings = settings if settings is not None else config.execution_settings()
    return factory(runtime, effective_settings)
