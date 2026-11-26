"""State owned by one interactive client session."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.domain.exceptions import ConfigurationError

if TYPE_CHECKING:
    from remote_code_assistant.client.commands.registry import CommandRegistry


@dataclass
class CommandContext:
    connection: HttpClient
    local_project: Path
    registry: CommandRegistry
    running: bool = True

    @property
    def project(self) -> str | None:
        return self.connection.metadata.project

    def require_project(self) -> str:
        if self.project is None:
            raise ConfigurationError("no project discovered; reconnect to the server")
        return self.project
