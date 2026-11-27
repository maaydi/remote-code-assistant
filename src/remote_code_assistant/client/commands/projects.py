from remote_code_assistant.cli import output
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import parse
from remote_code_assistant.client.context import CommandContext


class Projects(Command):
    def command(self) -> str:
        return "/projects"

    def group(self) -> str:
        return "Inspect"

    def documentation(self) -> str:
        return "/projects - List the projects the server exposes (one per server in 3.0). Example: /projects"

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parse("/projects", arguments)
        output.say(output.REMOTE, "projects:")
        for name in context.connection.projects().projects:
            output.echo(f"  {name}")
