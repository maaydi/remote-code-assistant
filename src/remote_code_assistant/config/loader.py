"""Layered configuration: defaults < file < ``RCA_*`` environment < command line."""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from remote_code_assistant.config.models import SECTIONS, Settings
from remote_code_assistant.config.paths import LOCAL_CONFIG_NAME, user_config_path
from remote_code_assistant.domain.exceptions import ConfigurationError

ENV_PREFIX = "RCA_"
ENV_ALIASES = {
    "RCA_TOKEN": ("security", "token"),
    "RCA_SERVER_URL": ("client", "server_url"),
}
# List settings cannot be written as one environment variable; they are read from the file only.
_FILE_ONLY = {("server", "exclude")}

# Settings removed in 5.0, with what replaces each one. Reported before validation so that an old file fails
# with instructions instead of a generic "extra inputs are not permitted".
REMOVED = {
    ("server", "project"): (
        "[server].project was removed in 5.0: set [server].projects_root to the folder that contains the "
        "repository; every Git repository directly inside it is served under its folder name"
    ),
    ("client", "project"): (
        "[client].project was removed in 5.0: set [client].projects_root to the folder that contains your "
        "clones (project NAME is <projects_root>/NAME), then run rca from inside a clone or use /use NAME"
    ),
    ("client", "use"): (
        "[client].use was removed in 5.0: run rca from inside <projects_root>/NAME, or switch in the session "
        "with /use NAME"
    ),
}
REMOVED_PROJECTS_TABLE = (
    "[projects.<name>] tables were removed in 5.0: the server serves every Git repository directly inside "
    "[server].projects_root (hide some with [server].exclude = [\"glob\"]), and the client finds project NAME "
    "at [client].projects_root/NAME"
)
REMOVED_ENV = {
    "RCA_SERVER_PROJECT": "RCA_SERVER_PROJECT was removed in 5.0; use RCA_SERVER_PROJECTS_ROOT",
    "RCA_CLIENT_PROJECT": "RCA_CLIENT_PROJECT was removed in 5.0; use RCA_CLIENT_PROJECTS_ROOT",
    "RCA_CLIENT_USE": "RCA_CLIENT_USE was removed in 5.0; run rca from inside the project's clone or use /use NAME",
}


def _discover(config: Path | None, env: Mapping[str, str]) -> Path | None:
    explicit = config or (Path(env["RCA_CONFIG"]).expanduser() if env.get("RCA_CONFIG") else None)
    if explicit:
        if not explicit.is_file():
            raise ConfigurationError(f"configuration file not found: {explicit}")
        return explicit
    for candidate in (Path.cwd() / LOCAL_CONFIG_NAME, user_config_path()):
        if candidate.is_file():
            return candidate
    return None


def _read_file(path: Path) -> dict[str, Any]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigurationError(f"cannot read configuration file {path}: {exc}") from exc
    return data


def _read_env(env: Mapping[str, str]) -> dict[str, dict[str, Any]]:
    layer: dict[str, dict[str, Any]] = {}
    for key, message in REMOVED_ENV.items():
        if env.get(key):
            raise ConfigurationError(message)
    for section, model in SECTIONS.items():
        for name in model.model_fields:
            if (section, name) in _FILE_ONLY:
                continue
            value = env.get(f"{ENV_PREFIX}{section.upper()}_{name.upper()}")
            if value or (value == "" and (section, name) == ("execution", "enabled_agents")):
                layer.setdefault(section, {})[name] = value
    for key, (section, name) in ENV_ALIASES.items():
        if env.get(key):
            layer.setdefault(section, {})[name] = env[key]
    return layer


def _reject_removed(data: Mapping[str, Any]) -> None:
    """Fail with migration instructions when a file still uses settings removed in 5.0."""
    if "projects" in data:
        raise ConfigurationError(REMOVED_PROJECTS_TABLE)
    for (section, name), message in REMOVED.items():
        values = data.get(section)
        if isinstance(values, Mapping) and name in values:
            raise ConfigurationError(message)


def load_settings(
    config: Path | None = None,
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
    env: Mapping[str, str] | None = None,
) -> Settings:
    """Load the effective settings from the current schema and environment variables."""
    env = os.environ if env is None else env
    path = _discover(config, env)
    data = _read_file(path) if path else {}
    for section in SECTIONS:
        if section in data and not isinstance(data[section], dict):
            raise ConfigurationError(f"[{section}] must be a configuration table")
        data.setdefault(section, {})
    _reject_removed(data)

    layers = [_read_env(env), overrides or {}]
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
    return settings


# --------------------------------------------------------------------- writing
def _scalars(value: Any) -> bool:
    """A list of plain values (``exclude = ["a", "b"]``), as opposed to an array of tables."""
    return isinstance(value, list) and not any(isinstance(item, Mapping) for item in value)


def _toml_value(value: Any) -> str:
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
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
                    f"{_toml_key(key)} = {_toml_value(value)}" for key, value in table.items() if value is not None
                )
                lines.append("")
            continue
        items = {
            k: v for k, v in values.items()
            if v is not None and not isinstance(v, Mapping) and (not isinstance(v, list) or (_scalars(v) and v))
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
            if not isinstance(tables, list) or _scalars(tables):
                continue
            for table in tables:
                if not isinstance(table, Mapping):
                    continue
                list_name = _toml_key(name)
                lines.append(f"[[{list_name}]]" if section == list_name else f"[[{section}.{list_name}]]")
                lines.extend(
                    f"{_toml_key(key)} = {_toml_value(value)}" for key, value in table.items() if value is not None
                )
                lines.append("")
    return "\n".join(lines)


def write_settings(path: Path, settings: Settings) -> None:
    """Write settings to TOML file, masking the token for security."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt" and path.is_file():
            os.chmod(path, 0o600)
        with open(path, "w", encoding="utf-8", opener=_private_file) as stream:
            data = settings.model_dump(mode="json")
            # Add agent names alongside their configs
            agents_with_names = [{"name": agent.name, **agent.model_dump(mode="json")} for agent in settings.agents]
            data["agents"] = agents_with_names
            token_value = settings.token  # the property already unwraps SecretStr
            data["security"]["token"] = token_value
            stream.write(render_toml(data))
    except OSError as exc:
        raise ConfigurationError(f"cannot write configuration file {path}: {exc}") from exc


def _private_file(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)
