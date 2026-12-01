from remote_code_assistant.cli import output
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import parse
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.exceptions import ConfigurationError


class Use(Command):
    """Select the project the session works on.

    A server exposes exactly one project in 3.0, so this confirms it; naming any other project is an
    error. Multi-project servers arrive with R5 without changing the command.
    """

    def command(self) -> str:
        return "/use"

    def group(self) -> str:
        return "Session"

    def completes(self) -> str | None:
        return "project"

    def documentation(self) -> str:
        return "/use [project] - Select the project to work on (confirm it when there is only one). Example: /use my-app"

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse("/use", arguments, positionals=1)
        available = context.connection.projects().projects
        current = context.require_project()
        wanted = parsed.positionals[0] if parsed.positionals else current
        if wanted not in available:
            raise ConfigurationError(f"unknown project {wanted!r}; available: {', '.join(available) or '(none)'}")
        context.connection.metadata.project = wanted
        output.say(output.REMOTE, f"using project {wanted!r}  ->  local {context.local_project}")
