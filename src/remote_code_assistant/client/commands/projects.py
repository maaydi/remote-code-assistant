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
        return (
            "/projects - List the projects the server offers you, the one in use, and the local clone each is "
            "mapped to. Switch with /use. Example: /projects"
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parse("/projects", arguments)
        names = context.connection.projects().projects
        context.projects = list(names)
        output.say(output.REMOTE, "projects:")
        width = max((len(name) for name in names), default=0)
        for name in names:
            active = name == context.project
            local = context.local_project if active else context.project_paths.get(name)
            if len(names) == 1 and not context.project_paths:
                output.echo(f"  {name}")  # one project and no mapping to show: keep the plain list
                continue
            where = f"->  {local}" if local is not None else "(no local mapping)"
            output.echo(f"  {name.ljust(width)}  {where}{'   (in use)' if active else ''}")
