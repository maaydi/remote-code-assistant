from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.exceptions import ConfigurationError


class Exit(Command):
    def command(self) -> str:
        return "/exit"

    def documentation(self) -> str:
        return "/exit - Close the client session. Example: /exit"

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        if arguments:
            raise ConfigurationError("usage: /exit")
        context.running = False
