from remote_code_assistant.cli import output
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import flag, parse
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.exceptions import ConfigurationError


class Help(Command):
    def command(self) -> str:
        return "/help"

    def group(self) -> str:
        return "Session"

    def completes(self) -> str | None:
        return "command"

    def documentation(self) -> str:
        return "/help [command] [--all] - Show commands by group, or one command in detail. Example: /help pull"

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse("/help", arguments, [flag("--all")], positionals=1)
        registry = context.registry
        if parsed.positionals:
            name = "/" + parsed.positionals[0].lstrip("/")
            command = registry.find(name)
            if command is None:
                raise ConfigurationError(f"unknown command: {name}")
            output.echo(f"  {command.documentation()}")
            return
        show_all = parsed.has("--all")
        output.echo("Commands:")
        for section, commands in registry.grouped(include_hidden=show_all):
            output.secho(f"\n{section}", bold=True)
            for command in commands:
                output.echo(f"  {command.documentation()}")
        if not show_all:
            output.echo("\n/help --all also lists commands normally hidden from help.")
