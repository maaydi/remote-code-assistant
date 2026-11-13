"""Strategy interface for every interactive client command."""

from __future__ import annotations

from abc import ABC, abstractmethod

from remote_code_assistant.client.context import CommandContext


class Command(ABC):
    @abstractmethod
    def command(self) -> str:
        """Return the slash command, for example /fetch."""

    @abstractmethod
    def documentation(self) -> str:
        """Return usage, description and examples displayed by /help."""

    @abstractmethod
    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        """Execute using the current client session."""
