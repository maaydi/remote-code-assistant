import typer

from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.context import CommandContext


class ChangeDirectory(Command):
    def command(self) -> str:
        return "/cd"

    def documentation(self) -> str:
        return "/cd - Disabled: the server's project is selected automatically."

    def is_enabled(self) -> bool:
        return False

    def on_disable(self, context: CommandContext, arguments: list[str]) -> None:
        typer.echo("/cd is disabled; the server's project is selected automatically.")

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        self.on_disable(context, arguments)
