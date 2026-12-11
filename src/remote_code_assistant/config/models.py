"""The validated shape of the configuration (one model per TOML section)."""

from __future__ import annotations

import re
import warnings
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from remote_code_assistant.config.paths import DEFAULT_REGISTRY_IMAGE, get_default_agent_image
from remote_code_assistant.config.prompts import validate_templates

MiB = 1024 * 1024

# A project name becomes a folder name (job history) and an URL query value, so it is kept plain.
PROJECT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_DEVICE_NAMES = {"con", "prn", "aux", "nul", *(f"com{n}" for n in range(1, 10)), *(f"lpt{n}" for n in range(1, 10))}


def check_project_name(name: str) -> str:
    """``name`` if it is a valid ``[projects.<name>]`` key, else ``ValueError`` saying what is allowed."""
    if not PROJECT_NAME.fullmatch(name) or name.endswith(".") or name.split(".")[0].lower() in _DEVICE_NAMES:
        raise ValueError(
            f"project name {name!r} is not allowed: use 1-64 letters, digits, '.', '_' or '-', "
            "starting with a letter or digit, and not a reserved device name"
        )
    return name


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ServerSettings(_Section):
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)
    project: Path | None = None
    tls_cert: Path | None = None
    tls_key: Path | None = None
    max_request_bytes: int = Field(default=1 * MiB, gt=0)
    max_file_bytes: int = Field(default=100 * MiB, gt=0)
    max_total_bytes: int = Field(default=1024 * MiB, gt=0)
    cache_ttl_seconds: float = Field(default=600, gt=0)
    # Jobs, their logs and the audit log live here (outside the project). Default: a per-project folder under
    # the user's state directory.
    state_dir: Path | None = None
    persist: bool = True
    retention_days: int = Field(default=30, gt=0)
    audit_log: bool = True
    # Authenticated requests per minute per token; failed logins are limited per client address. 0 disables.
    rate_limit_per_minute: int = Field(default=600, ge=0)


class NotificationSettings(_Section):
    """Where to announce that a job finished. URLs may embed a secret (ntfy topics); they are never logged."""

    webhook_url: str | None = None
    ntfy_url: str | None = None
    timeout: float = Field(default=10.0, gt=0)

    @field_validator("webhook_url", "ntfy_url")
    @classmethod
    def _http_url(cls, value: str | None) -> str | None:
        if value and not value.lower().startswith(("http://", "https://")):
            raise ValueError("notification URLs must start with http:// or https://")
        return value or None


class ExecutionSettings(_Section):
    """How many agent jobs one server runs at once, across all its projects."""

    # Each project still runs one job at a time. More than one overall is only allowed with the Docker runtime,
    # where every job has its own workspace copy; host mode edits the repository in place with no isolation.
    max_concurrent_jobs: int = Field(default=1, ge=1, le=64)


class ProjectSettings(_Section):
    """One ``[projects.<name>]`` table. The server reads ``path``, the client reads ``local_path``."""

    path: Path | None = None  # server: the Git repository this project serves
    enabled: bool = True  # server: ``false`` keeps the entry but does not serve it
    local_path: Path | None = None  # client: where this project's clone lives on this machine


class ClientSettings(_Section):
    server_url: str | None = None
    project: Path | None = None
    timeout: float = Field(default=120.0, gt=0)
    ca_cert: Path | None = None
    verify_tls: bool = True
    # Which of the server's projects to work on when it exposes several (``rca --use NAME``). Unset: the
    # project whose ``[projects.<name>] local_path`` is the current clone, or the server's only project.
    use: str | None = None

    @property
    def verify(self) -> bool | str:
        """The value httpx expects for ``verify``: a CA bundle path, or whether to verify at all."""
        return str(self.ca_cert) if self.ca_cert else self.verify_tls


class SecuritySettings(_Section):
    token: SecretStr | None = None
    # Named, scoped tokens (see ``rca token``). Re-read when the file changes, so rotation needs no restart.
    tokens_file: Path | None = None


class CopilotSettings(_Section):
    enabled: bool = False
    runtime: Literal["docker", "host"] = "docker"
    executable: str = Field(default="copilot", min_length=1)
    image: str = "rca-copilot:latest"
    timeout: int = Field(default=1800, gt=0)
    max_timeout: int = Field(default=3600, gt=0)
    max_output_bytes: int = Field(default=2 * MiB, gt=0)
    max_workspace_bytes: int = Field(default=1024 * MiB, gt=0)
    max_file_bytes: int = Field(default=100 * MiB, gt=0)
    max_jobs: int = Field(default=1000, gt=0)
    allowed_tools: str = "write,shell(git:*),shell(python:*),shell(pytest:*),shell(npm:*)"

    @model_validator(mode="after")
    def validate_timeout(self) -> CopilotSettings:
        if self.timeout > self.max_timeout:
            raise ValueError("copilot.timeout cannot exceed copilot.max_timeout")
        return self


class AgentConfig(_Section):
    """Configuration for one agent instance."""

    name: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="Unique agent identifier (lowercase recommended)",
    )

    enabled: bool = Field(default=True, description="Whether this agent is available on the server")

    runtime: Literal["docker", "host"] | None = Field(
        default=None,
        description=(
            "Runtime environment ('docker' or 'host'). If docker and image not set, "
            f"uses default registry image {DEFAULT_REGISTRY_IMAGE}/<name>:latest"
        ),
    )

    timeout: int = Field(default=1800, gt=0, description="Timeout in seconds (default 1800)")

    max_timeout: int = Field(default=3600, gt=0, description="Hard maximum for any agent")

    allowed_tools: str = Field(
        default="write,shell(git:*),shell(python:*),shell(pytest:*),shell(npm:*)",
        description=("Comma-separated tool allowlist. Use 'all' or omit to allow all tools."),
    )

    # Optional Docker-only field
    image: str | None = Field(
        default=None,
        description=("Docker image name if runtime='docker'. If omitted, uses registry default."),
    )
    executable: str = Field(default="copilot", min_length=1)
    max_output_bytes: int = Field(default=2 * MiB, gt=0)
    max_workspace_bytes: int = Field(default=1024 * MiB, gt=0)
    max_file_bytes: int = Field(default=100 * MiB, gt=0)
    max_jobs: int = Field(default=1000, gt=0)

    @field_validator("name")
    @classmethod
    def _lowercase_name(cls, value: str) -> str:
        if value != value.lower():
            raise ValueError("Agent name must be lowercase")
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value):
            raise ValueError("Agent name must use lowercase letters, digits, '_' or '-', starting with a letter")
        return value

    def execution_settings(self, defaults: CopilotSettings) -> CopilotSettings:
        data = self.model_dump(exclude={"name"})
        data["runtime"] = self.runtime or defaults.runtime
        data["image"] = self.image or (defaults.image if self.name == "copilot" else get_default_agent_image(self.name))
        return CopilotSettings.model_validate(data)

    @model_validator(mode="after")
    def validate_timeout(self) -> AgentConfig:
        if self.timeout > self.max_timeout:
            raise ValueError("agent.timeout cannot exceed agent.max_timeout")
        return self

    @model_validator(mode="after")
    def validate_runtime_and_image(self) -> AgentConfig:
        """Validate that image is provided when using Docker runtime."""
        if self.runtime == "docker" and not self.image:
            self.image = get_default_agent_image(self.name)
        return self


class Settings(_Section):
    server: ServerSettings = Field(default_factory=ServerSettings)
    client: ClientSettings = Field(default_factory=ClientSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    copilot: CopilotSettings = Field(default_factory=CopilotSettings)
    notifications: NotificationSettings = Field(default_factory=NotificationSettings)
    execution: ExecutionSettings = Field(default_factory=ExecutionSettings)
    # Client-side task templates for ``/run @name key=value``; a free-form table, not overridable by environment.
    prompts: dict[str, str] = Field(default_factory=dict)
    # ``[projects.<name>]``: the server's repositories (``path``) and/or the client's clones (``local_path``).
    projects: dict[str, ProjectSettings] = Field(default_factory=dict)
    agents: list[AgentConfig] = Field(default_factory=list)
    # Set by the loader; neither is part of the configuration itself.
    config_file: Path | None = Field(default=None, exclude=True)
    deprecations: list[str] = Field(default_factory=list, exclude=True)

    @field_validator("prompts")
    @classmethod
    def _valid_templates(cls, value: dict[str, str]) -> dict[str, str]:
        validate_templates(value)
        return value

    @field_validator("projects")
    @classmethod
    def _valid_project_names(cls, value: dict[str, ProjectSettings]) -> dict[str, ProjectSettings]:
        for name in value:
            check_project_name(name)
        return value

    @model_validator(mode="after")
    def _parallel_jobs_need_isolation(self) -> Settings:
        if self.execution.max_concurrent_jobs > 1 and (
            any(agent.enabled and (agent.runtime or self.copilot.runtime) != "docker" for agent in self.agents)
            or ((self.copilot.enabled or not self.agents) and self.copilot.runtime != "docker")
        ):
            raise ValueError(
                'execution.max_concurrent_jobs above 1 requires copilot.runtime = "docker": '
                "the host runtime edits the repositories in place and is not isolated"
            )
        return self

    @model_validator(mode="after")
    def migrate_legacy_copilot(self) -> Settings:
        """Convert an explicitly configured legacy [copilot] section to an agent entry."""
        if "copilot" not in self.model_fields_set:
            return self

        warnings.warn(
            "Legacy [copilot] section is deprecated. Migrate to [agents.copilot]; compatibility is retained in 3.x.",
            DeprecationWarning,
            stacklevel=2,
        )
        legacy_agent = AgentConfig(
            name="copilot",
            enabled=self.copilot.enabled,
            runtime=self.copilot.runtime,
            timeout=self.copilot.timeout,
            max_timeout=self.copilot.max_timeout,
            allowed_tools=self.copilot.allowed_tools or "all",
            image=self.copilot.image,
            executable=self.copilot.executable,
            max_output_bytes=self.copilot.max_output_bytes,
            max_workspace_bytes=self.copilot.max_workspace_bytes,
            max_file_bytes=self.copilot.max_file_bytes,
            max_jobs=self.copilot.max_jobs,
        )
        existing = next((agent for agent in self.agents if agent.name.lower() == "copilot"), None)
        if existing is not None:
            if existing.enabled and legacy_agent.enabled and existing != legacy_agent:
                raise ValueError("Duplicate enabled agent: copilot")
        else:
            self.agents.append(legacy_agent)
        return self

    @model_validator(mode="after")
    def validate_unique_agent_names(self) -> Settings:
        """Ensure enabled agents have unique names."""
        enabled_names: set[str] = set()
        for agent in self.agents:
            name = agent.name.lower()
            if agent.enabled and name in enabled_names:
                raise ValueError(f"Duplicate enabled agent: {agent.name}")
            if agent.enabled:
                enabled_names.add(name)
        return self

    @field_validator("agents", mode="before")
    @classmethod
    def _agent_tables(cls, value):
        if isinstance(value, dict):
            tables = []
            for name, config in value.items():
                if not isinstance(config, dict):
                    raise ValueError(f"[agents.{name}] must be a configuration table")
                if "name" in config and config["name"] != name:
                    raise ValueError(f"[agents.{name}] name must match its table key")
                tables.append({**config, "name": name})
            return tables
        return value

    @property
    def token(self) -> str | None:
        return self.security.token.get_secret_value() if self.security.token else None


SECTIONS: dict[str, type[_Section]] = {
    "server": ServerSettings,
    "client": ClientSettings,
    "security": SecuritySettings,
    "copilot": CopilotSettings,
    "notifications": NotificationSettings,
    "execution": ExecutionSettings,
}
