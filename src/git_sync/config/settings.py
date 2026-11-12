"""Layered configuration.

Precedence (highest first):
  1. command-line options
  2. environment variables  (GIT_SYNC_<SECTION>_<KEY>, plus GIT_SYNC_TOKEN and GIT_SYNC_PRODUCER_URL)
  3. configuration file      (--config, $GIT_SYNC_CONFIG, ./git-sync.toml, then the user config file)
  4. built-in defaults
"""

from __future__ import annotations

import json
import os
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from git_sync.domain.exceptions import ConfigurationError

ENV_PREFIX = "GIT_SYNC_"
ENV_ALIASES = {
    "GIT_SYNC_TOKEN": ("security", "token"),
    "GIT_SYNC_PRODUCER_URL": ("consumer", "producer_url"),
}
LOCAL_CONFIG_NAME = "git-sync.toml"
MiB = 1024 * 1024


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProducerSettings(_Section):
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)
    project: Path | None = None
    tls_cert: Path | None = None
    tls_key: Path | None = None
    max_request_bytes: int = Field(default=1 * MiB, gt=0)
    max_file_bytes: int = Field(default=100 * MiB, gt=0)
    max_total_bytes: int = Field(default=1024 * MiB, gt=0)
    cache_ttl_seconds: float = Field(default=600, gt=0)


class ConsumerSettings(_Section):
    producer_url: str | None = None
    project: Path | None = None
    timeout: float = Field(default=120.0, gt=0)
    ca_cert: Path | None = None
    verify_tls: bool = True


class SecuritySettings(_Section):
    token: SecretStr | None = None


class Settings(_Section):
    producer: ProducerSettings = Field(default_factory=ProducerSettings)
    consumer: ConsumerSettings = Field(default_factory=ConsumerSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    config_file: Path | None = Field(default=None, exclude=True)

    @property
    def token(self) -> str | None:
        return self.security.token.get_secret_value() if self.security.token else None


SECTIONS: dict[str, type[_Section]] = {
    "producer": ProducerSettings,
    "consumer": ConsumerSettings,
    "security": SecuritySettings,
}


def user_config_path() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "git-sync" / "config.toml"


def discover_config(explicit: Path | None, env: Mapping[str, str]) -> Path | None:
    if explicit is not None:
        if not explicit.is_file():
            raise ConfigurationError(f"configuration file not found: {explicit}")
        return explicit
    if env.get("GIT_SYNC_CONFIG"):
        path = Path(env["GIT_SYNC_CONFIG"]).expanduser()
        if not path.is_file():
            raise ConfigurationError(f"GIT_SYNC_CONFIG points to a missing file: {path}")
        return path
    for candidate in (Path.cwd() / LOCAL_CONFIG_NAME, user_config_path()):
        if candidate.is_file():
            return candidate
    return None


def _read_file(path: Path) -> dict[str, dict[str, Any]]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigurationError(f"cannot read configuration file {path}: {exc}") from exc
    unknown = set(data) - set(SECTIONS)
    if unknown:
        raise ConfigurationError(f"{path}: unknown section(s): {', '.join(sorted(unknown))}")
    return {k: dict(v) for k, v in data.items()}


def _read_env(env: Mapping[str, str]) -> dict[str, dict[str, Any]]:
    layer: dict[str, dict[str, Any]] = {}
    for section, model in SECTIONS.items():
        for name in model.model_fields:
            key = f"{ENV_PREFIX}{section.upper()}_{name.upper()}"
            if env.get(key):
                layer.setdefault(section, {})[name] = env[key]
    for key, (section, name) in ENV_ALIASES.items():
        if env.get(key):
            layer.setdefault(section, {})[name] = env[key]
    return layer


def load_settings(
    config: Path | None = None,
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
    env: Mapping[str, str] | None = None,
) -> Settings:
    env = os.environ if env is None else env
    path = discover_config(config, env)
    merged: dict[str, dict[str, Any]] = {name: {} for name in SECTIONS}
    layers = [_read_file(path) if path else {}, _read_env(env), overrides or {}]
    for layer in layers:
        for section, values in layer.items():
            merged[section].update({k: v for k, v in values.items() if v is not None})
    try:
        settings = Settings.model_validate(merged)
    except ValidationError as exc:
        raise ConfigurationError(f"invalid configuration: {exc}") from exc
    settings.config_file = path
    return settings


# --------------------------------------------------------------------- writing
def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    # JSON string escaping is a valid subset of TOML basic strings.
    return json.dumps(str(value), ensure_ascii=False)


def render_toml(data: Mapping[str, Mapping[str, Any]]) -> str:
    lines: list[str] = []
    for section, values in data.items():
        items = {k: v for k, v in values.items() if v is not None}
        if not items:
            continue
        lines.append(f"[{section}]")
        lines.extend(f"{key} = {_toml_value(value)}" for key, value in items.items())
        lines.append("")
    return "\n".join(lines)


def update_config_file(path: Path, updates: Mapping[str, Mapping[str, Any]]) -> None:
    """Merge ``updates`` into the TOML file at ``path`` (created if missing)."""
    data = _read_file(path) if path.is_file() else {}
    for section, values in updates.items():
        if section not in SECTIONS:
            raise ConfigurationError(f"unknown section {section!r}")
        data.setdefault(section, {}).update({k: v for k, v in values.items() if v is not None})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_toml(data), encoding="utf-8")
    if os.name != "nt":
        os.chmod(path, 0o600)  # may contain the shared token
