"""The validated shape of the configuration (one model per TOML section)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from remote_code_assistant.config.prompts import validate_templates

MiB = 1024 * 1024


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


class ClientSettings(_Section):
    server_url: str | None = None
    project: Path | None = None
    timeout: float = Field(default=120.0, gt=0)
    ca_cert: Path | None = None
    verify_tls: bool = True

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


class Settings(_Section):
    server: ServerSettings = Field(default_factory=ServerSettings)
    client: ClientSettings = Field(default_factory=ClientSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    copilot: CopilotSettings = Field(default_factory=CopilotSettings)
    notifications: NotificationSettings = Field(default_factory=NotificationSettings)
    # Client-side task templates for ``/run @name key=value``; a free-form table, not overridable by environment.
    prompts: dict[str, str] = Field(default_factory=dict)
    # Set by the loader; neither is part of the configuration itself.
    config_file: Path | None = Field(default=None, exclude=True)
    deprecations: list[str] = Field(default_factory=list, exclude=True)

    @field_validator("prompts")
    @classmethod
    def _valid_templates(cls, value: dict[str, str]) -> dict[str, str]:
        validate_templates(value)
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
}
