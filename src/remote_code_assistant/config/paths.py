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


def get_default_agent_image(name: str) -> str:
    """Return the default Docker image for an agent by name.

    Args:
        name: The agent name (e.g., "copilot", "gitingest-crawler").

    Returns:
        Full image reference like "ghcr.io/rca-agents/copilot".
    """
    return f"{DEFAULT_REGISTRY_IMAGE}/{name}"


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
