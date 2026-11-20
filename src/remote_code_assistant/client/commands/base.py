"""Strategy interface for every interactive client command."""

from __future__ import annotations

from abc import ABC, abstractmethod

import typer

from remote_code_assistant.client.context import CommandContext


class Command(ABC):
    def is_enabled(self) -> bool:
        """Return whether the command can execute."""
        return True

    def on_disable(self, context: CommandContext, arguments: list[str]) -> None:
        """Notify the user instead of executing a disabled command."""
        typer.echo(f"{self.command()} is disabled.")

    @abstractmethod
    def command(self) -> str:
        """Return the slash command, for example /fetch."""

    @abstractmethod
    def documentation(self) -> str:
        """Return usage, description and examples displayed by /help."""

    @abstractmethod
    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        """Execute using the current client session."""
