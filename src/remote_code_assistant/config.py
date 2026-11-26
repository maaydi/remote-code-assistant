"""RCA configuration with a compatibility bridge to the Git sync engine."""

from __future__ import annotations

import os
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from git_sync.config import settings as legacy
from git_sync.domain.exceptions import ConfigurationError

LOCAL_CONFIG_NAME = "remote-code-assistant.toml"


class ClientSettings(legacy.ConsumerSettings):
    producer_url: str | None = Field(default=None, alias="server_url")

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class CopilotSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    runtime: Literal["docker", "host"] = "docker"
    executable: str = Field(default="copilot", min_length=1)
    image: str = "rca-copilot:latest"
    timeout: int = Field(default=1800, gt=0)
    max_timeout: int = Field(default=3600, gt=0)
    max_output_bytes: int = Field(default=2 * 1024 * 1024, gt=0)
    max_workspace_bytes: int = Field(default=1024 * 1024 * 1024, gt=0)
    max_file_bytes: int = Field(default=100 * 1024 * 1024, gt=0)
    max_jobs: int = Field(default=1000, gt=0)
    allowed_tools: str = "write,shell(git:*),shell(python:*),shell(pytest:*),shell(npm:*)"

    @model_validator(mode="after")
    def validate_timeout(self) -> CopilotSettings:
        if self.timeout > self.max_timeout:
            raise ValueError("copilot.timeout cannot exceed copilot.max_timeout")
        return self


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    server: legacy.ProducerSettings = Field(default_factory=legacy.ProducerSettings)
    client: ClientSettings = Field(default_factory=ClientSettings)
    security: legacy.SecuritySettings = Field(default_factory=legacy.SecuritySettings)
    copilot: CopilotSettings = Field(default_factory=CopilotSettings)
    config_file: Path | None = Field(default=None, exclude=True)

    @property
    def token(self) -> str | None:
        return self.security.token.get_secret_value() if self.security.token else None

    def sync_settings(self) -> legacy.Settings:
        return legacy.Settings(
            producer=self.server,
            consumer=legacy.ConsumerSettings.model_validate(self.client.model_dump()),
            security=self.security,
            config_file=self.config_file,
        )


def user_config_path() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "remote-code-assistant" / "config.toml"


def _read(path: Path) -> dict[str, Any]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigurationError(f"cannot read configuration file {path}: {exc}") from exc
    for old, new in (("producer", "server"), ("consumer", "client")):
        if old in data:
            if new in data:
                raise ConfigurationError(f"cannot combine [{old}] and [{new}] in {path}")
            data[new] = data.pop(old)
    return data


def load_settings(
    config: Path | None = None,
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
    env: Mapping[str, str] | None = None,
) -> Settings:
    env = os.environ if env is None else env
    explicit = config or (Path(env["RCA_CONFIG"]).expanduser() if env.get("RCA_CONFIG") else None)
    if explicit:
        if not explicit.is_file():
            raise ConfigurationError(f"configuration file not found: {explicit}")
        path = explicit
    else:
        path = next(
            (p for p in (Path.cwd() / LOCAL_CONFIG_NAME, user_config_path()) if p.is_file()),
            None,
        )
        if path is None:
            path = legacy.discover_config(None, env)

    data = _read(path) if path else {}
    models = {
        "server": legacy.ProducerSettings, "client": ClientSettings,
        "security": legacy.SecuritySettings, "copilot": CopilotSettings,
    }
    for section, model in models.items():
        if section in data and not isinstance(data[section], dict):
            raise ConfigurationError(f"[{section}] must be a configuration table")
        values = data.setdefault(section, {})
        if section == "client" and "producer_url" in values:
            if "server_url" in values:
                raise ConfigurationError("cannot combine client.server_url and client.producer_url")
            values["server_url"] = values.pop("producer_url")
    for prefix in ("GIT_SYNC_", "RCA_"):
        for section, model in models.items():
            env_section = (
                {"server": "producer", "client": "consumer"}.get(section, section)
                if prefix == "GIT_SYNC_" else section
            )
            for field in model.model_fields:
                key = "server_url" if field == "producer_url" else field
                env_field = field if prefix == "GIT_SYNC_" else key
                value = env.get(f"{prefix}{env_section.upper()}_{env_field.upper()}")
                if value:
                    data[section][key] = value
        aliases = {
            f"{prefix}TOKEN": ("security", "token"),
            f"{prefix}{'PRODUCER' if prefix == 'GIT_SYNC_' else 'SERVER'}_URL": ("client", "server_url"),
        }
        for key, (section, field) in aliases.items():
            if env.get(key):
                data[section][field] = env[key]
    for section, values in (overrides or {}).items():
        data.setdefault(section, {}).update({k: v for k, v in values.items() if v is not None})
    try:
        settings = Settings.model_validate(data)
    except ValidationError as exc:
        raise ConfigurationError(f"invalid configuration: {exc}") from exc
    settings.config_file = path
    return settings


def write_settings(path: Path, settings: Settings) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt" and path.is_file():
            os.chmod(path, 0o600)
        with open(path, "w", encoding="utf-8", opener=_private_file) as stream:
            data = settings.model_dump(mode="json", by_alias=True)
            data["security"]["token"] = settings.token
            stream.write(legacy.render_toml(data))
    except OSError as exc:
        raise ConfigurationError(f"cannot write configuration file {path}: {exc}") from exc


def _private_file(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)
