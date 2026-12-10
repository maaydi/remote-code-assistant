"""Configuration: models, file discovery, layered loading and writing."""

from remote_code_assistant.config.loader import load_settings, render_toml, write_settings
from remote_code_assistant.config.models import (
    AgentConfig,
    ClientSettings,
    CopilotSettings,
    ExecutionSettings,
    NotificationSettings,
    ProjectSettings,
    SecuritySettings,
    ServerSettings,
    Settings,
    check_project_name,
)
from remote_code_assistant.config.paths import LOCAL_CONFIG_NAME, user_config_path

__all__ = [
    "LOCAL_CONFIG_NAME",
    "AgentConfig",
    "ClientSettings",
    "CopilotSettings",
    "ExecutionSettings",
    "NotificationSettings",
    "ProjectSettings",
    "SecuritySettings",
    "ServerSettings",
    "Settings",
    "check_project_name",
    "load_settings",
    "render_toml",
    "user_config_path",
    "write_settings",
]
