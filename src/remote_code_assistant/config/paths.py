"""Where configuration files live."""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

LOCAL_CONFIG_NAME = "remote-code-assistant.toml"


def config_home() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


DEFAULT_REGISTRY_IMAGE = "ghcr.io/rca-agents"


BUNDLED_AGENT_IMAGES: dict[str, str] = {
    "copilot": "rca-copilot:latest",
    "claude": "rca-claude:latest",
}


def get_default_agent_image(name: str) -> str:
    """Keep built-in agent images; other providers supply or build their own images."""
    return BUNDLED_AGENT_IMAGES.get(name, f"{DEFAULT_REGISTRY_IMAGE}/{name}:latest")


def user_config_path() -> Path:
    return config_home() / "remote-code-assistant" / "config.toml"


def state_home() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")


def default_state_dir(project_root: Path) -> Path:
    """Per-project server state, so two servers on one machine never share a job history."""
    digest = hashlib.sha256(str(project_root.resolve()).encode("utf-8")).hexdigest()[:10]
    return state_home() / "remote-code-assistant" / f"{project_root.name}-{digest}"
