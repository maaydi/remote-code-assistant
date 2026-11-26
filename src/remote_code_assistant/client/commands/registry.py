"""Command registration and shell-style argument parsing."""

from __future__ import annotations

import shlex
from collections.abc import Iterable

from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.exceptions import ConfigurationError


class CommandRegistry:
    def __init__(self, commands: Iterable[Command] = ()) -> None:
        self._commands: dict[str, Command] = {}
        for command in commands:
            self.register(command)

    @property
    def commands(self) -> tuple[Command, ...]:
        return tuple(self._commands.values())

    def register(self, command: Command) -> None:
        name = command.command()
        if not name.startswith("/") or len(name) < 2 or any(c.isspace() for c in name):
            raise ValueError(f"invalid slash command: {name!r}")
        if name in self._commands:
            raise ValueError(f"duplicate command: {name}")
        self._commands[name] = command

    def dispatch(self, line: str, context: CommandContext) -> None:
        try:
            parts = shlex.split(line)
        except ValueError as exc:
            raise ConfigurationError(f"invalid command arguments: {exc}") from exc
        if not parts:
            return
        command = self._commands.get(parts[0])
        if command is None:
            raise ConfigurationError(f"unknown command {parts[0]!r}; type /help")
        if command.is_enabled():
            command.execute(context, parts[1:])
        else:
            command.on_disable(context, parts[1:])
