"""State owned by one interactive client session."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.models import CapabilitiesResponse

if TYPE_CHECKING:
    from remote_code_assistant.client.commands.registry import CommandRegistry


@dataclass
class CommandContext:
    connection: HttpClient
    local_project: Path
    registry: CommandRegistry
    running: bool = True
    verify_tls: bool = True
    # What the server reported about itself, filled in lazily (see client.commands.info.load_capabilities).
    capabilities: CapabilitiesResponse | None = None
    # ``[prompts]`` of the client configuration: name -> template text, for ``/run @name``.
    prompts: dict[str, str] = field(default_factory=dict)
    # ``[projects.<name>] local_path`` of the client configuration: the local clone of each remote project.
    project_paths: dict[str, Path] = field(default_factory=dict)
    # The project names the server offers this token (refreshed by /projects and /use).
    projects: list[str] = field(default_factory=list)

    @property
    def project(self) -> str | None:
        return self.connection.metadata.project

    def require_project(self) -> str:
        if self.project is None:
            raise ConfigurationError("no project discovered; reconnect to the server")
        return self.project
