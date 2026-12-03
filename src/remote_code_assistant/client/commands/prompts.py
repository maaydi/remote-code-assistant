"""/prompts: the task templates defined in the client configuration."""

from __future__ import annotations

from remote_code_assistant.cli import output
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import parse
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.config.prompts import placeholders

_EXAMPLE = (
    "  [prompts]\n"
    '  implement = "Implement Task {task} from arch/Plan.md, run the tests, and fix failures."'
)


class Prompts(Command):
    """Lists ``[prompts]`` templates; reads only the local configuration."""

    def command(self) -> str:
        return "/prompts"

    def group(self) -> str:
        return "Run"

    def documentation(self) -> str:
        return (
            "/prompts - List the task templates from the [prompts] section of your configuration, with the "
            "values each needs. Run one with /run @name key=value. Example: /prompts"
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parse("/prompts", arguments)
        if not context.prompts:
            output.say(output.LOCAL, "no prompt templates. Define them in your client configuration file:")
            output.echo(_EXAMPLE)
            output.echo("Then run: /run @implement task=T001")
            return
        output.say(output.LOCAL, f"{len(context.prompts)} prompt template(s); run one with /run @name key=value:")
        for name in sorted(context.prompts):
            text = context.prompts[name]
            needs = "".join(f" {key}=..." for key in placeholders(text))
            shown = " ".join(text.split())
            output.echo(f"  @{name}{needs}")
            output.secho(f"      {shown[:100]}{'...' if len(shown) > 100 else ''}", dim=True)
