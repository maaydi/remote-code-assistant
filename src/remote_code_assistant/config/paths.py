"""Where configuration files live."""

from __future__ import annotations

import os
import sys
from pathlib import Path

LOCAL_CONFIG_NAME = "remote-code-assistant.toml"


def config_home() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def user_config_path() -> Path:
    return config_home() / "remote-code-assistant" / "config.toml"
