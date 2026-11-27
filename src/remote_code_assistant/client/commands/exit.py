from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import parse
from remote_code_assistant.client.context import CommandContext


class Exit(Command):
    def command(self) -> str:
        return "/exit"

    def group(self) -> str:
        return "Session"

    def documentation(self) -> str:
        return "/exit (or /quit) - Close the session. Example: /exit"

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parse("/exit", arguments)
        context.running = False
