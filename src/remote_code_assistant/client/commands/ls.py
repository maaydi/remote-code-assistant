from remote_code_assistant.cli import output
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import parse
from remote_code_assistant.client.context import CommandContext


class Ls(Command):
    """List the server's projects; the server is the source of truth for which ones exist."""

    def command(self) -> str:
        return "/ls"

    def group(self) -> str:
        return "Session"

    def documentation(self) -> str:
        return (
            "/ls - List the projects on the server and where each one's clone is on this machine "
            "(<projects_root>/NAME); * marks the project in use. Switch with /use NAME. Example: /ls"
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parse("/ls", arguments)
        names = context.connection.projects(refresh=True).projects
        context.projects = list(names)
        if not names:
            output.say(output.REMOTE, "the server has no project you can use")
            return
        width = max(len(name) for name in names)
        for name in names:
            clone = context.projects_root / name
            where = str(clone) if clone.is_dir() else f"(no local clone yet: {clone})"
            mark = "*" if name == context.project else " "
            output.echo(f"{mark} {name.ljust(width)}  {where}")
