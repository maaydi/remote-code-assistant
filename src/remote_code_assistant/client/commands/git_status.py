from remote_code_assistant.cli.pull import render_summary
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.exceptions import ConfigurationError


class GitStatus(Command):
    def command(self) -> str:
        return "/status"

    def documentation(self) -> str:
        return "/status [--no-untracked] - Show remote Git changes. Example: /status"

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        if any(arg != "--no-untracked" for arg in arguments):
            raise ConfigurationError("usage: /status [--no-untracked]")
        context.require_project()
        summary = context.connection.status(include_untracked="--no-untracked" not in arguments)
        render_summary(summary, context.connection.base_url, label="Server")
