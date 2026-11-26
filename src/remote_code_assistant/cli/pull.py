"""Rendering and the preview → confirm → apply flow shared by the REPL and the scriptable CLI."""

from __future__ import annotations

import typer

from remote_code_assistant.cli.common import human_size, warn
from remote_code_assistant.domain.enums import ConflictStrategy, FileOperation
from remote_code_assistant.domain.exceptions import ConflictError
from remote_code_assistant.domain.models import ChangeSummary, FileChangeSummary, SkippedFile
from remote_code_assistant.sync.service import PullService, SyncPlan, SyncResult


# --------------------------------------------------------------- rendering
def _line(change: FileChangeSummary) -> str:
    return f"{change.operation.code}  {change.display}"


def _render_skipped(skipped: list[SkippedFile]) -> None:
    if skipped:
        typer.secho("\nNot transferred by the server:", fg=typer.colors.YELLOW)
        for item in skipped:
            typer.echo(f"!  {item.path}  ({item.reason})")


def render_summary(summary: ChangeSummary, url: str, *, label: str = "Server") -> None:
    repo = summary.repository
    head = f" @ {repo.head[:10]}" if repo.head else ""
    typer.echo(f"{label} {url}: repository {repo.name!r}, branch {repo.branch or '(detached)'}{head}\n")
    if not summary.files:
        typer.echo("No pending changes.")
    for change in summary.files:
        typer.echo(_line(change))
    _render_skipped(summary.skipped)
    if summary.files:
        typer.echo(f"\nTotal: {len(summary.files)} files ({human_size(summary.total_size)})")


def render_plan(plan: SyncPlan, *, source: str = "server") -> None:
    for message in plan.warnings:
        warn(message)
    typer.echo(f"Changes available from {source}:\n")
    for ev in plan.evaluations:
        text = _line(ev.change)
        if ev.conflicts:
            reasons = "; ".join(f"{c.path}: {c.reason}" for c in ev.conflicts)
            typer.secho(f"{text}    [CONFLICT: {reasons}]", fg=typer.colors.RED)
        elif ev.up_to_date:
            typer.secho(f"{text}    [already up to date]", dim=True)
        else:
            typer.echo(text)
    _render_skipped(plan.change_set.skipped)
    typer.echo(f"\nTotal: {len(plan.evaluations)} files ({human_size(plan.change_set.total_size)})")


def render_result(result: SyncResult) -> None:
    counts = result.counts()
    typer.secho(f"\nSuccessfully synchronized {len(result.applied)} files.\n", fg=typer.colors.GREEN)
    labels = [("Modified", FileOperation.MODIFIED), ("Added", FileOperation.ADDED),
              ("Deleted", FileOperation.DELETED), ("Renamed", FileOperation.RENAMED)]
    if counts[FileOperation.COPIED]:
        labels.append(("Copied", FileOperation.COPIED))
    for label, op in labels:
        typer.echo(f"{label + ':':<10}{counts[op]}")
    if result.up_to_date:
        typer.echo(f"Already up to date: {len(result.up_to_date)}")
    if result.skipped_conflicts:
        typer.secho(f"Skipped (conflicts): {len(result.skipped_conflicts)}", fg=typer.colors.YELLOW)
        for conflict in result.skipped_conflicts:
            typer.echo(f"   {conflict.path}: {conflict.reason}")
    if result.overwritten_conflicts:
        typer.secho(f"Overwritten local modifications: {len(result.overwritten_conflicts)}", fg=typer.colors.YELLOW)
    for message in result.warnings:
        warn(message)
    if result.backup_dir:
        typer.echo(f"\nBackup of replaced files: {result.backup_dir}")
    typer.echo("\nYour local Git working tree is ready for review.")


# -------------------------------------------------------------------- flow
def fetch_and_apply(
    service: PullService,
    *,
    strategy: ConflictStrategy = ConflictStrategy.ABORT,
    dry_run: bool = False,
    yes: bool = False,
    include_untracked: bool = True,
    source: str = "server",
) -> None:
    """Preview, confirm and apply the server's pending changes to the local working tree."""
    change_set = service.fetch(include_untracked=include_untracked)
    plan = service.prepare(change_set)

    if not plan.evaluations:
        typer.echo(f"No pending changes on the {source}.")
        _render_skipped(change_set.skipped)
        return
    render_plan(plan, source=source)

    conflicts = plan.conflicts
    if dry_run:
        typer.echo("\nDry run: no files were changed.")
        if conflicts:
            typer.echo(f"{len(conflicts)} conflict(s) would block a normal pull "
                       "(use --skip-conflicts or --force).")
        return
    if len(plan.up_to_date) == len(plan.evaluations):
        typer.echo("\nLocal project is already up to date.")
        return
    if conflicts and strategy is ConflictStrategy.ABORT:
        typer.secho(
            "\nNothing was applied: local modifications would be overwritten. Commit or stash them, "
            "or re-run with --skip-conflicts (apply the rest) or --force (overwrite, backup kept).",
            fg=typer.colors.RED, err=True,
        )
        raise ConflictError(conflicts)
    if conflicts and strategy is ConflictStrategy.FORCE:
        warn(f"--force will OVERWRITE {len(conflicts)} locally modified file(s); "
             "originals are kept in the backup directory.")
    if not yes and not typer.confirm("\nApply these changes?", default=False):
        typer.echo("Aborted. No files were changed.")
        raise typer.Exit(1)

    render_result(service.apply(plan, strategy))
