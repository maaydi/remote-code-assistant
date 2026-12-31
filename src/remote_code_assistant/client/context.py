"""State owned by one interactive client session."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.client.projects import NO_PROJECT, check_local_clone
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.models import CapabilitiesResponse

if TYPE_CHECKING:
    from remote_code_assistant.client.commands.registry import CommandRegistry


@dataclass
class CommandContext:
    connection: HttpClient
    # This machine's projects folder: the clone of project NAME is ``<projects_root>/NAME``.
    projects_root: Path
    registry: CommandRegistry
    running: bool = True
    verify_tls: bool = True
    # What the server reported about itself, filled in lazily (see client.commands.info.load_capabilities).
    capabilities: CapabilitiesResponse | None = None
    # ``[prompts]`` of the client configuration: name -> template text, for ``/run @name``.
    prompts: dict[str, str] = field(default_factory=dict)
    # The project names the server offers this token (refreshed by /ls and /use).
    projects: list[str] = field(default_factory=list)
    # The project before the last /use, for ``/use -``.
    previous_project: str | None = None
    # A local-only command (``rca commit``) names its clone directly instead of through a project.
    local_override: Path | None = None
    # What the message for a missing project says: how to choose one in a session, or on the command line.
    no_project_message: str = NO_PROJECT

    @property
    def project(self) -> str | None:
        return self.connection.metadata.project

    @property
    def local_project(self) -> Path | None:
        """Where the selected project's clone is on this machine (it may not exist yet)."""
        if self.local_override is not None:
            return self.local_override
        return None if self.project is None else self.projects_root / self.project

    def require_project(self) -> str:
        if self.project is None:
            raise ConfigurationError(self.no_project_message)
        return self.project

    def require_local_clone(self) -> Path:
        """The selected project's clone, which must exist and be a Git working tree (for /pull, /diff ...)."""
        if self.local_override is not None:
            return self.local_override
        name = self.require_project()
        return check_local_clone(self.projects_root / name, name)

    def select(self, name: str | None) -> None:
        """Switch the session to ``name`` (``None``: no project); what the server said about the old one is stale."""
        if name != self.project:
            self.previous_project = self.project
            self.connection.metadata.project = name
            self.capabilities = None
