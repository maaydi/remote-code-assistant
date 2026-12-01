"""Rendering and the preview -> confirm -> apply flow behind ``/pull`` and ``rca pull``."""

from __future__ import annotations

import typer

from remote_code_assistant.cli import output
from remote_code_assistant.cli.common import human_size, warn
from remote_code_assistant.domain.enums import ConflictStrategy, FileOperation
from remote_code_assistant.domain.exceptions import ConflictError
from remote_code_assistant.domain.models import FileChangeSummary, SkippedFile
from remote_code_assistant.sync.service import PullService, SyncPlan, SyncResult


# --------------------------------------------------------------- rendering
def change_line(change: FileChangeSummary) -> str:
    return f"{change.operation.code}  {change.display}"


def render_skipped(skipped: list[SkippedFile]) -> None:
    if skipped:
        output.secho("\nNot transferred by the server:", fg=typer.colors.YELLOW)
        for item in skipped:
            output.echo(f"!  {item.path}  ({item.reason})")


def render_plan(plan: SyncPlan) -> None:
    for message in plan.warnings:
        warn(message)
    output.say(output.REMOTE, f"{len(plan.evaluations)} pending change(s):")
    for ev in plan.evaluations:
        text = change_line(ev.change)
        if ev.conflicts:
            reasons = "; ".join(f"{c.path}: {c.reason}" for c in ev.conflicts)
            output.secho(f"{text}    [CONFLICT: {reasons}]", fg=typer.colors.RED)
        elif ev.up_to_date:
            output.secho(f"{text}    [already up to date]", dim=True)
        else:
            output.echo(text)
    render_skipped(plan.change_set.skipped)
    output.echo(f"\nTotal: {len(plan.evaluations)} files ({human_size(plan.change_set.total_size)})")


def render_result(result: SyncResult) -> None:
    counts = result.counts()
    output.ok(
        output.LOCAL,
        f"applied {len(result.applied)} change(s). Review with git diff, then commit locally with git.",
    )
    labels = [("modified", FileOperation.MODIFIED), ("added", FileOperation.ADDED),
              ("deleted", FileOperation.DELETED), ("renamed", FileOperation.RENAMED),
              ("copied", FileOperation.COPIED)]
    summary = ", ".join(f"{label} {counts[op]}" for label, op in labels if counts[op])
    if summary:
        output.echo(f"        {summary}")
    if result.up_to_date:
        output.echo(f"        already up to date: {len(result.up_to_date)}")
    if result.skipped_conflicts:
        output.secho(f"Skipped (conflicts): {len(result.skipped_conflicts)}", fg=typer.colors.YELLOW)
        for conflict in result.skipped_conflicts:
            output.echo(f"   {conflict.path}: {conflict.reason}")
    if result.overwritten_conflicts:
        output.secho(f"Overwritten local modifications: {len(result.overwritten_conflicts)}", fg=typer.colors.YELLOW)
    for message in result.warnings:
        warn(message)
    if result.backup_dir:
        output.echo(f"Backup of replaced files: {result.backup_dir}")
    if result.applied:
        output.echo("Changed your mind? /undo restores the files as they were before this pull.")


# -------------------------------------------------------------------- flow
def pull_and_apply(
    service: PullService,
    *,
    strategy: ConflictStrategy = ConflictStrategy.ABORT,
    dry_run: bool = False,
    yes: bool = False,
    include_untracked: bool = True,
) -> None:
    """Preview, confirm and apply the remote working-tree changes to the LOCAL working tree."""
    change_set = service.fetch(include_untracked=include_untracked)
    plan = service.prepare(change_set)

    if not plan.evaluations:
        output.say(output.REMOTE, "no pending changes.")
        render_skipped(change_set.skipped)
        return
    render_plan(plan)

    conflicts = plan.conflicts
    pending = [ev for ev in plan.evaluations if not ev.up_to_date]
    if dry_run:
        output.say(
            output.LOCAL,
            f"would apply {len(pending)} change(s), {len(conflicts)} conflicts. Nothing written.",
        )
        if conflicts:
            output.echo("        Conflicts block a normal pull (use --skip-conflicts or --force).")
        return
    if not pending:
        output.say(output.LOCAL, "already up to date. Nothing to apply.")
        return
    if conflicts and strategy is ConflictStrategy.ABORT:
        output.secho(
            "\nNothing was applied: local modifications would be overwritten. Commit or stash them, "
            "or re-run with --skip-conflicts (apply the rest) or --force (overwrite, backup kept).",
            fg=typer.colors.RED, err=True,
        )
        raise ConflictError(conflicts)
    if conflicts and strategy is ConflictStrategy.FORCE:
        warn(f"--force will OVERWRITE {len(conflicts)} locally modified file(s); "
             "originals are kept in the backup directory.")
    to_apply = [ev for ev in pending if not (ev.conflicts and strategy is ConflictStrategy.SKIP)]
    if not yes and not output.confirm(f"\nApply {len(to_apply)} change(s) to your LOCAL working tree?"):
        output.echo("Aborted. No files were changed.")
        raise typer.Exit(1)

    render_result(service.apply(plan, strategy))
