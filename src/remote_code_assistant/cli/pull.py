"""Rendering and the preview -> confirm -> apply flow behind ``/pull`` and ``rca pull``."""

from __future__ import annotations

import shlex
from pathlib import Path

import typer

from remote_code_assistant.cli import output
from remote_code_assistant.cli.common import human_size, warn
from remote_code_assistant.domain.enums import ConflictStrategy, FileOperation
from remote_code_assistant.domain.exceptions import ConfigurationError, ConflictError, RcaError
from remote_code_assistant.domain.models import FileChangeSummary, SkippedFile
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.sync import branch
from remote_code_assistant.sync.service import PullService, SyncPlan, SyncResult


# --------------------------------------------------------------- rendering
def change_line(change: FileChangeSummary) -> str:
    return f"{change.operation.code}  {change.display}"


def render_skipped(skipped: list[SkippedFile]) -> None:
    if skipped:
        output.secho("\nNot transferred by the server:", fg=typer.colors.YELLOW)
        for item in skipped:
            output.echo(f"!  {item.path}  ({item.reason})")


def render_plan(plan: SyncPlan, heading: str = "pending change(s)") -> None:
    for message in plan.warnings:
        warn(message)
    output.say(output.REMOTE, f"{len(plan.evaluations)} {heading}:")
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
        f"applied {len(result.applied)} change(s). Review with git diff, then commit locally "
        '(/commit -m "message", or git commit).',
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


def check_patch_target(root: Path, target: Path) -> Path:
    """Validate ``--as-patch`` before anything is fetched: a new file, in an existing folder, outside ``.git``."""
    target = target.expanduser().resolve()
    if target.exists():
        raise ConfigurationError(f"{target} already exists; choose another file name (nothing is overwritten)")
    if not target.parent.is_dir():
        raise ConfigurationError(f"the folder {target.parent} does not exist")
    if target.is_relative_to(gitcmd.git_dir(root).resolve()):
        raise ConfigurationError("the patch cannot be written inside .git")
    return target


def _write_patch(service: PullService, plan: SyncPlan, strategy: ConflictStrategy, target: Path) -> None:
    patch = service.patch(plan, strategy)
    if not patch.included:
        output.say(output.LOCAL, "nothing to put in a patch. No file was written.")
    else:
        with open(target, "xb") as stream:  # exclusive: never replaces a file that appeared meanwhile
            stream.write(patch.text.encode("utf-8"))
        output.ok(
            output.LOCAL,
            f"wrote a patch of {len(patch.included)} change(s) to {target}. Your working tree was not touched.",
        )
        output.echo(f"        Apply it with: git apply {shlex.quote(str(target))}")
    for name, reason in patch.omitted:
        warn(f"not in the patch: {name} ({reason})")


# -------------------------------------------------------------------- flow
def pull_and_apply(
    service: PullService,
    *,
    strategy: ConflictStrategy = ConflictStrategy.ABORT,
    dry_run: bool = False,
    yes: bool = False,
    include_untracked: bool = True,
    job_id: str | None = None,
    to_branch: str | None = None,
    as_patch: Path | None = None,
) -> None:
    """Preview, confirm and apply the remote working-tree changes to the LOCAL working tree.

    ``job_id`` limits them to what one job changed; ``to_branch`` applies them on a new local branch;
    ``as_patch`` writes them to a patch file instead of applying anything.
    """
    if to_branch is not None:
        branch.check_new_branch(service.root, to_branch)
    if as_patch is not None:
        as_patch = check_patch_target(service.root, as_patch)
    change_set = service.fetch(include_untracked=include_untracked, job_id=job_id)
    plan = service.prepare(change_set)
    if not plan.evaluations:
        output.say(output.REMOTE, f"job {job_id[:12]} changed no files." if job_id else "no pending changes.")
        render_skipped(change_set.skipped)
        return
    render_plan(plan, f"change(s) from job {job_id[:12]}" if job_id else "pending change(s)")

    conflicts = plan.conflicts
    pending = [ev for ev in plan.evaluations if not ev.up_to_date]
    if as_patch is not None:
        if not pending:
            output.say(output.LOCAL, "already up to date. Nothing to put in a patch.")
            return
        if conflicts and strategy is ConflictStrategy.ABORT:
            output.secho(
                "\nNo patch was written: local modifications would be overwritten by it. Commit or stash them, "
                "or re-run with --skip-conflicts (leave those files out) or --force (include them).",
                fg=typer.colors.RED, err=True,
            )
            raise ConflictError(conflicts)
        _write_patch(service, plan, strategy, as_patch)
        return
    if dry_run:
        where = f" on a new branch {to_branch!r}" if to_branch else ""
        output.say(
            output.LOCAL,
            f"would apply {len(pending)} change(s){where}, {len(conflicts)} conflicts. Nothing written.",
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
    question = f"\nApply {len(to_apply)} change(s) to your LOCAL working tree?"
    if to_branch:
        question = f"\nCreate the LOCAL branch {to_branch} and apply {len(to_apply)} change(s) to your working tree?"
    if not yes and not output.confirm(question):
        output.echo("Aborted. No files were changed.")
        raise typer.Exit(1)

    switch = branch.create_and_switch(service.root, to_branch) if to_branch else None
    if switch is not None:
        was = switch.previous_branch or f"detached HEAD at {switch.previous_head[:7]}"
        output.ok(output.LOCAL, f"created branch {switch.name} from {was} and switched to it.")
    try:
        result = service.apply(plan, strategy)
    except BaseException:
        if switch is not None:
            _leave_branch(service.root, switch)
        raise
    render_result(result)
    if switch is not None:
        output.echo(f"        You are on {switch.name}. Commit with /commit -m \"message\"; "
                    f"{switch.previous_branch or 'your previous HEAD'} is untouched.")


def _leave_branch(root: Path, switch: branch.BranchSwitch) -> None:
    """The apply failed and rolled back: also take back the branch that was created for it."""
    try:
        branch.undo_switch(root, switch)
        output.echo(f"The branch {switch.name} was removed again.", err=True)
    except RcaError as exc:
        warn(f"could not remove the branch {switch.name} ({exc}); switch back and delete it with git.")
