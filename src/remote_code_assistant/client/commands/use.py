from remote_code_assistant.cli import output
from remote_code_assistant.cli.common import warn
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import parse
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.client.projects import check_local_clone
from remote_code_assistant.domain.exceptions import ConfigurationError, ServerNotFoundError


class Use(Command):
    """Switch the session to another of the server's projects.

    The server decides whether the project exists. Its clone on this machine is ``<projects_root>/NAME``; a
    missing clone is only a warning, because remote commands (/run, /jobs, /logs) work without one.
    """

    def command(self) -> str:
        return "/use"

    def group(self) -> str:
        return "Session"

    def completes(self) -> str | None:
        return "project"

    def documentation(self) -> str:
        return (
            "/use [NAME | -] - Switch to the server's project NAME; later commands run on it, and its clone here "
            "is <projects_root>/NAME. '-' goes back to the previous project; no argument shows the current one. "
            "Example: /use my-app"
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse("/use", arguments, positionals=1)
        if not parsed.positionals:
            self._show(context)
            return
        wanted = parsed.positionals[0]
        if wanted == "-":
            if context.previous_project is None:
                raise ConfigurationError("no previous project to go back to")
            wanted = context.previous_project
        try:
            name = context.connection.project(wanted).name
        except ServerNotFoundError as exc:
            raise ConfigurationError(f'no project with name "{wanted}" on the server') from exc
        if name not in context.projects:
            context.projects = [*context.projects, name]
        context.select(name)
        clone = context.projects_root / name
        output.say(output.REMOTE, f"using {name}  ->  {clone}")
        try:
            check_local_clone(clone, name)
        except ConfigurationError as exc:
            warn(f"{exc}. /pull, /diff, /status and other local commands need it; /run, /jobs and /logs do not.")

    @staticmethod
    def _show(context: CommandContext) -> None:
        if context.project is None:
            output.echo("no project selected; /ls lists the server's projects, /use NAME switches to one")
            return
        output.echo(f"{context.project}  ->  {context.local_project}")
