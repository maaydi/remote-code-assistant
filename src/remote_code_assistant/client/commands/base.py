"""Strategy interface for every interactive client command."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod

from remote_code_assistant.cli import output
from remote_code_assistant.client.context import CommandContext

# Help sections, in display order. A command outside these (a test or plugin) lands in "Other".
GROUPS = ("Session", "Inspect", "Run", "Sync", "Remote Git")

_OPTION = re.compile(r"(?<![\w-])--[a-z][a-z-]*")


class Command(ABC):
    def is_enabled(self) -> bool:
        """Return whether the command can execute."""
        return True

    def on_disable(self, context: CommandContext, arguments: list[str]) -> None:
        """Notify the user instead of executing a disabled command."""
        output.echo(f"{self.command()} is disabled.")

    def group(self) -> str:
        """Help section: one of :data:`GROUPS`."""
        return "Other"

    def hidden(self) -> bool:
        """Hidden commands are listed only by ``/help --all`` (reserved names, for example)."""
        return False

    def completes(self) -> str | None:
        """What the first argument is, for tab completion: ``"job"``, ``"project"``, ``"command"``, ``"template"`` or None."""
        return None

    def options(self) -> tuple[str, ...]:
        """The ``--options`` the command accepts, read from its documentation so the two cannot drift apart."""
        return tuple(dict.fromkeys(_OPTION.findall(self.documentation())))

    @abstractmethod
    def command(self) -> str:
        """Return the slash command, for example /pull."""

    @abstractmethod
    def documentation(self) -> str:
        """Return usage, description and an example, displayed by /help."""

    @abstractmethod
    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        """Execute using the current client session."""
