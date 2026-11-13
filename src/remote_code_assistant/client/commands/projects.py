import typer

from git_sync.domain.exceptions import ConfigurationError
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.context import CommandContext


class Projects(Command):
    def command(self) -> str:
        return "/projects"

    def documentation(self) -> str:
        return "/projects - List the project exposed by this server. Example: /projects"

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        if arguments:
            raise ConfigurationError("usage: /projects")
        typer.echo("Available projects:\n")
        for name in context.connection.projects().projects:
            typer.echo(f"  {name}")
