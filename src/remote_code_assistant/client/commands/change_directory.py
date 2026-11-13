import typer

from git_sync import gitcmd
from git_sync.domain.exceptions import ConfigurationError
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.context import CommandContext


class ChangeDirectory(Command):
    def command(self) -> str:
        return "/cd"

    def documentation(self) -> str:
        return '/cd <project> - Select the server project, not a path. Example: /cd "my app"'

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        if len(arguments) != 1:
            raise ConfigurationError("usage: /cd <project>")
        name = arguments[0]
        if name not in context.connection.projects().projects:
            raise ConfigurationError(f"unknown remote project {name!r}; use /projects")
        root = gitcmd.repo_root(context.local_project)
        context.local_project = root
        context.connection.metadata.project = name
        typer.secho(f"Connected to remote project: {name}", fg=typer.colors.GREEN)
        typer.echo(f"Local project: {root}")
