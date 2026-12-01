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
            alias = registry.alias(name)
            if alias is not None and alias.deprecated:
                output.echo(f"{name} is deprecated and will be removed in 4.0; use {alias.hint}\n")
            output.echo(f"  {command.documentation()}")
            return
        show_all = parsed.has("--all")
        output.echo("Commands:")
        for section, commands in registry.grouped(include_hidden=show_all):
            output.secho(f"\n{section}", bold=True)
            for command in commands:
                output.echo(f"  {command.documentation()}")
        deprecated = [alias for alias in registry.aliases if alias.deprecated]
        if show_all and deprecated:
            output.secho("\nDeprecated (removed in 4.0)", bold=True)
            for alias in deprecated:
                output.echo(f"  {alias.name} -> {alias.hint}")
        elif not show_all:
            output.echo("\n/help --all also lists deprecated and reserved commands.")
