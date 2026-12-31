"""/diff: review changes before pulling them. Reads, writes nothing."""

from __future__ import annotations

import typer

from remote_code_assistant.cli import output
from remote_code_assistant.cli.common import warn
from remote_code_assistant.cli.pull import render_skipped
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import flag, parse
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.enums import FileOperation
from remote_code_assistant.domain.exceptions import ServerNotFoundError
from remote_code_assistant.sync.diff import BINARY_NOTICE, clean_selector
from remote_code_assistant.sync.service import FileDelta, PullService


def render_diff(text: str) -> None:
    """Print a unified diff: file headers bold, hunk markers cyan, additions green, removals red."""
    for line in text.splitlines():
        if line.startswith(("+++ ", "--- ")):
            output.secho(line, bold=True)
        elif line.startswith("@@"):
            output.secho(line, fg=typer.colors.CYAN)
        elif line.startswith("+"):
            output.secho(line, fg=typer.colors.GREEN)
        elif line.startswith("-"):
            output.secho(line, fg=typer.colors.RED)
        else:
            output.echo(line)


def _heading(code: str, display: str, extra: str = "") -> None:
    output.secho(f"\n{code}  {display}{extra}", bold=True)


def _render_delta(delta: FileDelta) -> None:
    change = delta.change
    conflict = f"    [CONFLICT: {'; '.join(c.reason for c in delta.conflicts)}]" if delta.conflicts else ""
    _heading(change.operation.code, change.display, conflict)
    if delta.note:
        output.echo(f"  ({delta.note})")
    elif delta.binary:
        output.echo(f"  {BINARY_NOTICE}")
    elif delta.diff:
        render_diff(delta.diff)
    else:
        output.echo("  (no difference in content; the file mode or line endings differ)")


class Diff(Command):
    """What /pull would change in your LOCAL files (default), or what the agent changed on the server."""

    def command(self) -> str:
        return "/diff"

    def group(self) -> str:
        return "Sync"

    def documentation(self) -> str:
        return (
            "/diff [path] [--remote] [--no-untracked] - Show, as a unified diff, what /pull would change in your "
            "LOCAL files; --remote shows instead what the agent changed on the server since its last commit. "
            "path limits it to one file or directory. Example: /diff src/api"
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse("/diff", arguments, [flag("--remote"), flag("--no-untracked")], positionals=1)
        context.require_project()
        selector = clean_selector(parsed.positionals[0] if parsed.positionals else None)
        include_untracked = not parsed.has("--no-untracked")
        if parsed.has("--remote"):
            self._remote(context, selector, include_untracked)
        else:
            self._local(context, selector, include_untracked)

    @staticmethod
    def _local(context: CommandContext, selector: str, include_untracked: bool) -> None:
        service = PullService(context.require_local_clone(), context.connection)
        change_set = service.fetch(include_untracked=include_untracked)
        plan = service.prepare(change_set)
        for message in plan.warnings:
            warn(message)
        deltas = service.preview(plan, selector)
        scope = f" under {selector!r}" if selector else ""
        if not deltas:
            already = len(plan.up_to_date)
            if not plan.evaluations:
                output.say(output.REMOTE, "no pending changes.")
            elif selector and any(not ev.up_to_date for ev in plan.evaluations):
                output.say(output.LOCAL, f"nothing to pull{scope}; other files have pending changes (see /status).")
            else:
                output.say(output.LOCAL, f"already up to date ({already} file(s) match). Nothing to pull.")
            render_skipped(change_set.skipped)
            return
        output.say(output.LOCAL, f"{len(deltas)} file(s) would change{scope}: your LOCAL tree -> the REMOTE one")
        for delta in deltas:
            _render_delta(delta)
        render_skipped(change_set.skipped)
        conflicts = sum(1 for delta in deltas if delta.conflicts)
        tail = f" {conflicts} conflict(s) block a plain pull." if conflicts else ""
        output.say(output.LOCAL, f"nothing was written.{tail} Run /pull to apply.")

    @staticmethod
    def _remote(context: CommandContext, selector: str, include_untracked: bool) -> None:
        change_set = context.connection.create_change_set(include_untracked)
        try:
            diff = context.connection.change_diff(change_set.change_id, selector or None)
        except ServerNotFoundError as exc:
            raise ServerNotFoundError(
                "the server has no diff for this snapshot (it expired, or the server is older than 3.1: "
                "upgrade it, or use /diff without --remote)"
            ) from exc
        scope = f" under {selector!r}" if selector else ""
        if not diff.files:
            output.say(output.REMOTE, f"no pending changes{scope}.")
            render_skipped(change_set.skipped)
            return
        output.say(output.REMOTE, f"{len(diff.files)} changed file(s){scope}, compared with the server's last commit:")
        for item in diff.files:
            label = f"{item.old_path} -> {item.path}" if item.old_path else item.path
            _heading(item.operation.code, label)
            if item.binary:
                output.echo(f"  {BINARY_NOTICE}")
            elif item.diff:
                render_diff(item.diff)
            elif item.operation is FileOperation.DELETED:
                output.echo("  (empty file removed)")
            elif item.operation is FileOperation.ADDED:
                output.echo("  (empty file)")
            else:
                output.echo("  (no difference in content)")
        if diff.truncated:
            output.secho("More files changed; the diff was cut to keep the response small. Narrow it with a path.",
                         fg=typer.colors.YELLOW)
        render_skipped(change_set.skipped)
