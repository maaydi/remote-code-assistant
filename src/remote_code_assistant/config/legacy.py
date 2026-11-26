"""Compatibility with the configuration of the former ``git-sync`` product (support ends in 4.0).

Every legacy input keeps working. Each one that is actually used adds a message to ``notes`` that
names its replacement; the loader exposes them as ``Settings.deprecations`` and the CLI prints them.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from remote_code_assistant.config import paths
from remote_code_assistant.domain.exceptions import ConfigurationError

ENV_PREFIX = "GIT_SYNC_"
CONFIG_NAME = "git-sync.toml"
SECTION_RENAMES = {"producer": "server", "consumer": "client"}  # legacy section -> current section
_LEGACY_SECTIONS = {new: old for old, new in SECTION_RENAMES.items()}


def note(legacy: str, replacement: str) -> str:
    return f"{legacy} is deprecated and will stop working in 4.0; use {replacement}"


def user_config_path() -> Path:
    return paths.config_home() / "git-sync" / "config.toml"


def discover(env: Mapping[str, str], notes: list[str]) -> Path | None:
    """Find a configuration file at a legacy name or location (checked after the current ones)."""
    if env.get("GIT_SYNC_CONFIG"):
        path = Path(env["GIT_SYNC_CONFIG"]).expanduser()
        if not path.is_file():
            raise ConfigurationError(f"GIT_SYNC_CONFIG points to a missing file: {path}")
        notes.append(note("GIT_SYNC_CONFIG", "RCA_CONFIG"))
        return path
    for candidate, replacement in (
        (Path.cwd() / CONFIG_NAME, Path.cwd() / paths.LOCAL_CONFIG_NAME),
        (user_config_path(), paths.user_config_path()),
    ):
        if candidate.is_file():
            notes.append(note(f"configuration file {candidate}", f"{replacement}"))
            return candidate
    return None


def translate_file(data: dict[str, Any], path: Path, notes: list[str]) -> None:
    """Rewrite legacy sections and keys of a parsed configuration file in place."""
    for old, new in SECTION_RENAMES.items():
        if old in data:
            if new in data:
                raise ConfigurationError(f"cannot combine [{old}] and [{new}] in {path}")
            data[new] = data.pop(old)
            notes.append(note(f"[{old}] in {path}", f"[{new}]"))
    client = data.get("client")
    if isinstance(client, dict) and "producer_url" in client:
        if "server_url" in client:
            raise ConfigurationError("cannot combine client.server_url and client.producer_url")
        client["server_url"] = client.pop("producer_url")
        notes.append(note(f"client.producer_url in {path}", "client.server_url"))


def read_env(
    env: Mapping[str, str], fields: Mapping[str, Iterable[str]], notes: list[str],
) -> dict[str, dict[str, Any]]:
    """Read ``GIT_SYNC_*`` variables. ``fields`` maps each current section to its field names."""
    layer: dict[str, dict[str, Any]] = {}

    def use(name: str, section: str, field: str, replacement: str) -> None:
        if env.get(name):
            layer.setdefault(section, {})[field] = env[name]
            notes.append(note(name, replacement))

    for section, names in fields.items():
        for field in names:
            # The former consumer setting was called ``producer_url``.
            old_field = "producer_url" if (section, field) == ("client", "server_url") else field
            use(
                f"{ENV_PREFIX}{_LEGACY_SECTIONS.get(section, section).upper()}_{old_field.upper()}",
                section, field, f"RCA_{section.upper()}_{field.upper()}",
            )
    use("GIT_SYNC_TOKEN", "security", "token", "RCA_TOKEN")
    use("GIT_SYNC_PRODUCER_URL", "client", "server_url", "RCA_SERVER_URL")
    return layer
