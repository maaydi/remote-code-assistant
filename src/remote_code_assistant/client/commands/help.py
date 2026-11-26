import typer

from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.exceptions import ConfigurationError


class Help(Command):
    def command(self) -> str:
        return "/help"

    def documentation(self) -> str:
        return "/help [command] - Show command documentation. Example: /help fetch"

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        if len(arguments) > 1:
            raise ConfigurationError("usage: /help [command]")
        commands = context.registry.commands
        if arguments:
            name = "/" + arguments[0].lstrip("/")
            commands = tuple(c for c in commands if c.command() == name)
            if not commands:
                raise ConfigurationError(f"unknown command: {name}")
        typer.echo("Available commands:\n")
        for command in commands:
            typer.echo(f"  {command.documentation()}")
