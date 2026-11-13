"""State owned by one interactive client session."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from git_sync.domain.exceptions import ConfigurationError
from remote_code_assistant.client.connection import ServerClient

if TYPE_CHECKING:
    from remote_code_assistant.client.commands.registry import CommandRegistry


@dataclass
class CommandContext:
    connection: ServerClient
    local_project: Path
    registry: CommandRegistry
    running: bool = True

    @property
    def project(self) -> str | None:
        return self.connection.metadata.project

    def require_project(self) -> str:
        if self.project is None:
            raise ConfigurationError("no project selected; use /projects and /cd <project>")
        return self.project
