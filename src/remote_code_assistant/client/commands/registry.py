"""Command registration, deprecated aliases and shell-style argument parsing."""

from __future__ import annotations

import shlex
from collections.abc import Iterable
from dataclasses import dataclass

from remote_code_assistant.cli.common import deprecated
from remote_code_assistant.client.commands.base import GROUPS, Command
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.exceptions import ConfigurationError


@dataclass(frozen=True)
class Alias:
    """A deprecated name that runs another command and prints one deprecation line.

    ``before``/``after`` are arguments added around the user's own: ``/copilot …`` is
    ``/run --agent copilot …`` and ``/job <id>`` is ``/logs <id> --follow``.
    """

    name: str
    target: str
    hint: str  # what to use instead, as shown in the deprecation line
    before: tuple[str, ...] = ()
    after: tuple[str, ...] = ()
    deprecated: bool = True  # False: a plain synonym such as /quit, silent and not listed as deprecated


def _check_name(name: str) -> None:
    if not name.startswith("/") or len(name) < 2 or any(c.isspace() for c in name):
        raise ValueError(f"invalid slash command: {name!r}")


class CommandRegistry:
    def __init__(self, commands: Iterable[Command] = (), aliases: Iterable[Alias] = ()) -> None:
        self._commands: dict[str, Command] = {}
        self._aliases: dict[str, Alias] = {}
        for command in commands:
            self.register(command)
        for alias in aliases:
            self.register_alias(alias)

    @property
    def commands(self) -> tuple[Command, ...]:
        """Every registered command, hidden ones included."""
        return tuple(self._commands.values())

    @property
    def aliases(self) -> tuple[Alias, ...]:
        return tuple(self._aliases.values())

    def grouped(self, *, include_hidden: bool = False) -> list[tuple[str, list[Command]]]:
        """Commands by help section, in :data:`GROUPS` order (unknown sections last)."""
        sections: dict[str, list[Command]] = {}
        for command in self._commands.values():
            if include_hidden or not command.hidden():
                sections.setdefault(command.group(), []).append(command)
        order = [name for name in GROUPS if name in sections]
        order += [name for name in sections if name not in GROUPS]
        return [(name, sections[name]) for name in order]

    def visible_names(self) -> list[str]:
        """Names to offer for completion: neither aliases nor hidden commands."""
        return [c.command() for c in self._commands.values() if not c.hidden()]

    def register(self, command: Command) -> None:
        name = command.command()
        _check_name(name)
        if name in self._commands or name in self._aliases:
            raise ValueError(f"duplicate command: {name}")
        self._commands[name] = command

    def register_alias(self, alias: Alias) -> None:
        _check_name(alias.name)
        if alias.name in self._commands or alias.name in self._aliases:
            raise ValueError(f"duplicate command: {alias.name}")
        if alias.target not in self._commands:
            raise ValueError(f"alias {alias.name} points to unknown command {alias.target}")
        self._aliases[alias.name] = alias

    def find(self, name: str) -> Command | None:
        """The command a name resolves to (through an alias if need be)."""
        alias = self._aliases.get(name)
        return self._commands.get(alias.target if alias else name)

    def alias(self, name: str) -> Alias | None:
        return self._aliases.get(name)

    def dispatch(self, line: str, context: CommandContext) -> None:
        try:
            parts = shlex.split(line)
        except ValueError as exc:
            raise ConfigurationError(f"invalid command arguments: {exc}") from exc
        if not parts:
            return
        name, arguments = parts[0], parts[1:]
        alias = self._aliases.get(name)
        if alias is not None:
            if alias.deprecated:
                deprecated(alias.name, alias.hint)
            name, arguments = alias.target, [*alias.before, *arguments, *alias.after]
        command = self._commands.get(name)
        if command is None:
            raise ConfigurationError(f"unknown command {name!r}; type /help")
        if command.is_enabled():
            command.execute(context, arguments)
        else:
            command.on_disable(context, arguments)
