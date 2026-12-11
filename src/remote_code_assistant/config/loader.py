"""Layered configuration: defaults < file < legacy ``GIT_SYNC_*`` < ``RCA_*`` environment < command line."""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from remote_code_assistant.config import legacy
from remote_code_assistant.config.models import SECTIONS, Settings
from remote_code_assistant.config.paths import LOCAL_CONFIG_NAME, user_config_path
from remote_code_assistant.domain.exceptions import ConfigurationError

ENV_PREFIX = "RCA_"
ENV_ALIASES = {
    "RCA_TOKEN": ("security", "token"),
    "RCA_SERVER_URL": ("client", "server_url"),
}


def _discover(config: Path | None, env: Mapping[str, str], notes: list[str]) -> Path | None:
    explicit = config or (Path(env["RCA_CONFIG"]).expanduser() if env.get("RCA_CONFIG") else None)
    if explicit:
        if not explicit.is_file():
            raise ConfigurationError(f"configuration file not found: {explicit}")
        return explicit
    for candidate in (Path.cwd() / LOCAL_CONFIG_NAME, user_config_path()):
        if candidate.is_file():
            return candidate
    return legacy.discover(env, notes)


def _read_file(path: Path, notes: list[str]) -> dict[str, Any]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigurationError(f"cannot read configuration file {path}: {exc}") from exc
    legacy.translate_file(data, path, notes)
    return data


def _read_env(env: Mapping[str, str]) -> dict[str, dict[str, Any]]:
    layer: dict[str, dict[str, Any]] = {}
    for section, model in SECTIONS.items():
        for name in model.model_fields:
            value = env.get(f"{ENV_PREFIX}{section.upper()}_{name.upper()}")
            if value:
                layer.setdefault(section, {})[name] = value
    for key, (section, name) in ENV_ALIASES.items():
        if env.get(key):
            layer.setdefault(section, {})[name] = env[key]
    return layer


def load_settings(
    config: Path | None = None,
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
    env: Mapping[str, str] | None = None,
) -> Settings:
    """Load the effective settings. Legacy inputs are honoured and listed in ``Settings.deprecations``."""
    env = os.environ if env is None else env
    notes: list[str] = []
    path = _discover(config, env, notes)
    data = _read_file(path, notes) if path else {}
    for section in SECTIONS:
        if section in data and not isinstance(data[section], dict):
            raise ConfigurationError(f"[{section}] must be a configuration table")
        if section in data or section != "copilot":
            data.setdefault(section, {})

    field_names = {section: model.model_fields for section, model in SECTIONS.items()}
    layers = [legacy.read_env(env, field_names, notes), _read_env(env), overrides or {}]
    for layer in layers:
        for section, values in layer.items():
            filtered = {k: v for k, v in values.items() if v is not None}
            if filtered:
                data.setdefault(section, {}).update(filtered)
    try:
        settings = Settings.model_validate(data)
    except ValidationError as exc:
        raise ConfigurationError(f"invalid configuration: {exc}") from exc
    settings.config_file = path
    settings.deprecations = list(dict.fromkeys(notes))  # de-duplicated, in the order discovered
    return settings


# --------------------------------------------------------------------- writing
def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    # JSON string escaping is a valid subset of TOML basic strings.
    return json.dumps(str(value), ensure_ascii=False)


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key, ensure_ascii=False)


def render_toml(data: Mapping[str, Mapping[str, Any]]) -> str:
    """TOML for ``{section: {key: value}}``; a value that is itself a mapping becomes a ``[section.key]`` table."""
    lines: list[str] = []
    for section, values in data.items():
        if isinstance(values, list):
            for table in values:
                if not isinstance(table, Mapping):
                    continue
                lines.append(f"[[{_toml_key(section)}]]")
                lines.extend(
                    f"{_toml_key(key)} = {_toml_value(value)}"
                    for key, value in table.items()
                    if value is not None
                )
                lines.append("")
            continue
        items = {
            k: v
            for k, v in values.items()
            if v is not None and not isinstance(v, (Mapping, list))
        }
        if items:
            lines.append(f"[{section}]")
            lines.extend(f"{_toml_key(key)} = {_toml_value(value)}" for key, value in items.items())
            lines.append("")
        for name, table in values.items():
            nested = {k: v for k, v in table.items() if v is not None} if isinstance(table, Mapping) else {}
            if nested:
                lines.append(f"[{section}.{_toml_key(name)}]")
                lines.extend(f"{_toml_key(key)} = {_toml_value(value)}" for key, value in nested.items())
                lines.append("")
        for name, tables in values.items():
            if not isinstance(tables, list):
                continue
            for table in tables:
                if not isinstance(table, Mapping):
                    continue
                list_name = _toml_key(name)
                lines.append(f"[[{list_name}]]" if section == list_name else f"[[{section}.{list_name}]]")
                lines.extend(
                    f"{_toml_key(key)} = {_toml_value(value)}"
                    for key, value in table.items()
                    if value is not None
                )
                lines.append("")
    return "\n".join(lines)


def write_settings(path: Path, settings: Settings) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt" and path.is_file():
            os.chmod(path, 0o600)
        with open(path, "w", encoding="utf-8", opener=_private_file) as stream:
            data = settings.model_dump(mode="json")
            data["agents"] = [
                {"name": agent.name, **agent.execution_settings(settings.copilot).model_dump(mode="json")}
                for agent in settings.agents
            ]
            data.pop("copilot")
            if not data["agents"] and settings.copilot.enabled:
                data["copilot"] = settings.copilot.model_dump(mode="json")
            data["security"]["token"] = settings.token
            stream.write(render_toml(data))
    except OSError as exc:
        raise ConfigurationError(f"cannot write configuration file {path}: {exc}") from exc


def _private_file(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)
