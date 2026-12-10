from remote_code_assistant.cli import output
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import parse
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.client.projects import no_mapping_message
from remote_code_assistant.domain.exceptions import ConfigurationError, RcaError
from remote_code_assistant.git import cmd as gitcmd


class Use(Command):
    """Select the project the session works on.

    With one project on the server this confirms it. With several, ``/use NAME`` switches the session to that
    project *and* to its local clone, which the client configuration must name
    (``[projects.NAME] local_path``): pulling one project's changes into another project's clone would be a
    mistake that is easy to make and hard to notice.
    """

    def command(self) -> str:
        return "/use"

    def group(self) -> str:
        return "Session"

    def completes(self) -> str | None:
        return "project"

    def documentation(self) -> str:
        return (
            "/use [project] - Select the project to work on, together with its local clone "
            "([projects.NAME] local_path in your configuration). Without a name, confirm the current one. "
            "Example: /use my-app"
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse("/use", arguments, positionals=1)
        available = context.connection.projects().projects
        context.projects = list(available)
        current = context.require_project()
        wanted = parsed.positionals[0] if parsed.positionals else current
        if wanted not in available:
            raise ConfigurationError(f"unknown project {wanted!r}; available: {', '.join(available) or '(none)'}")
        if wanted != current:
            local = context.project_paths.get(wanted)
            if local is None:
                raise ConfigurationError(no_mapping_message(wanted))
            try:
                gitcmd.repo_root(local)
            except RcaError as exc:
                raise ConfigurationError(f"the local_path of project {wanted!r} is not usable: {exc}") from exc
            context.connection.metadata.project = wanted
            context.local_project = local
            context.capabilities = None  # what the server told us (agent, limits) was about the previous project
        output.say(output.REMOTE, f"using project {wanted!r}  ->  local {context.local_project}")
