"""/commit: commit the files of the last /pull in the LOCAL clone. Never pushes."""

from __future__ import annotations

import typer

from remote_code_assistant.cli import output
from remote_code_assistant.cli.common import warn
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import flag, option, parse
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.sync.localcommit import LocalCommitService


class Commit(Command):
    """A Git commit of exactly what the last /pull wrote, made in your LOCAL clone (hooks run, nothing is pushed)."""

    def command(self) -> str:
        return "/commit"

    def group(self) -> str:
        return "Sync"

    def documentation(self) -> str:
        return (
            '/commit -m "message" [--author "Name <email>"] [--yes | -y] - Commit, in your LOCAL clone, exactly the '
            "files the last /pull wrote; your Git hooks run and nothing is pushed. The server is not contacted "
            '(use /checkpoint to commit on the REMOTE server repository). Example: /commit -m "Add login page"'
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse("/commit", arguments, [option("--message", "-m"), option("--author"), flag("--yes", "-y")])
        message = parsed.get("--message") or ""
        if not message.strip():
            raise ConfigurationError('/commit requires a message: /commit -m "message"')
        service = LocalCommitService(context.require_local_clone())
        plan = service.plan()
        if plan is None:
            output.say(output.LOCAL, "nothing to commit: no /pull is on record in this clone (or it was undone).")
            return
        if plan.already_committed:
            output.say(output.LOCAL, "the last pull was already committed. Run /pull again for newer changes.")
            return
        if not plan.items:
            output.say(output.LOCAL, "the files of the last pull already match HEAD (or are ignored). Nothing to commit.")
            return
        when = plan.record.created_at.replace("T", " ")[:19]
        output.say(
            output.LOCAL,
            f"{len(plan.items)} file(s) from the last pull{f' ({when} UTC)' if when else ''}"
            f" to commit on {plan.branch or '(detached HEAD)'}:",
        )
        for item in plan.items:
            output.echo(f"  {item.code}  {item.path}")
        if plan.unchanged:
            output.secho(f"  {len(plan.unchanged)} other pulled file(s) need no commit.", dim=True)
        question = f"\nCommit {len(plan.items)} file(s) in your LOCAL repository?"
        if not parsed.has("--yes") and not output.confirm(question):
            output.echo("Aborted. Nothing was committed.")
            raise typer.Exit(1)
        result = service.commit(plan, message, parsed.get("--author"))
        output.ok(
            output.LOCAL,
            f"committed {result.commit[:7]} on {result.branch or '(detached HEAD)'}"
            f" ({result.files} file(s)). Nothing was pushed.",
        )
        for text in result.warnings:
            warn(text)
