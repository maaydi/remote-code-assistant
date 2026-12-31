"""/undo: restore the LOCAL working tree to its state before the last /pull."""

from __future__ import annotations

import typer

from remote_code_assistant.cli import output
from remote_code_assistant.cli.common import warn
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import flag, parse
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.sync.undo import UndoPlan, UndoService


def _render_plan(plan: UndoPlan) -> None:
    when = plan.created_at.replace("T", " ")[:19]
    output.say(output.LOCAL, f"the last pull{f' ({when} UTC)' if when else ''} changed {len(plan.items)} file(s):")
    for item in plan.items:
        verb = "remove " if item.added_by_pull else "restore"
        line = f"  {verb}  {item.path}"
        if item.drift:
            output.secho(f"{line}    [{item.drift.upper()}]", fg=typer.colors.RED)
        else:
            output.echo(line)


class Undo(Command):
    """Reverse the last /pull using the backups it wrote. Local only; the server is not contacted."""

    def command(self) -> str:
        return "/undo"

    def group(self) -> str:
        return "Sync"

    def documentation(self) -> str:
        return (
            "/undo [--dry-run] [--force] [--yes | -y] - Restore your LOCAL working tree to its state before the "
            "last /pull, from the backups that pull kept. Files you changed since are left alone unless --force. "
            "Example: /undo --dry-run"
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse("/undo", arguments, [flag("--dry-run"), flag("--force"), flag("--yes", "-y")])
        service = UndoService(context.require_local_clone())
        plan = service.plan()
        if plan is None:
            output.say(output.LOCAL, "nothing to undo: no earlier /pull in this clone (or it was already undone).")
            return
        if not plan.items:
            if not parsed.has("--dry-run"):
                service.apply(plan)  # records it as undone so the next /undo looks further back
            output.say(output.LOCAL, "the files of the last pull already have their earlier content. Nothing to restore.")
            return
        _render_plan(plan)
        drifted = plan.drifted
        if parsed.has("--dry-run"):
            output.say(output.LOCAL, "nothing was written.")
            if drifted:
                output.echo("        Files changed since the pull block a plain /undo (use --force to overwrite them).")
            return
        if drifted and not parsed.has("--force"):
            output.secho(
                "\nNothing was restored: some files changed after the pull. Review or save them, "
                "or run /undo --force (their current content is kept in a backup).",
                fg=typer.colors.RED, err=True,
            )
            service.apply(plan)  # raises ConflictError (exit 4) naming the files
        if drifted:
            warn(f"--force will OVERWRITE {len(drifted)} file(s) changed since the pull; originals go to a backup.")
        if not parsed.has("--yes") and not output.confirm(
            f"\nRestore {len(plan.items)} file(s) in your LOCAL working tree to their state before the last /pull?"
        ):
            output.echo("Aborted. No files were changed.")
            raise typer.Exit(1)
        result = service.apply(plan, force=parsed.has("--force"))
        output.ok(output.LOCAL, f"restored {len(result.restored)} file(s), removed {len(result.removed)}.")
        for message in result.warnings:
            warn(message)
        if result.backup_dir:
            output.echo(f"Backup of the files it replaced: {result.backup_dir}")
