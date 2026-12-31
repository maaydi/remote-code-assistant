from __future__ import annotations

import typer

from remote_code_assistant.cli import output
from remote_code_assistant.cli.common import human_size
from remote_code_assistant.cli.pull import change_line, render_skipped
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import flag, parse
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.models import FileChangeSummary, StatusGroup
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.sync.presence import Presence, local_presence

_COLORS = {Presence.IN_SYNC: None, Presence.MISSING: typer.colors.YELLOW, Presence.DIFFERS: typer.colors.RED}


class Status(Command):
    """Remote changes, each marked with whether your LOCAL tree already has it. Writes nothing."""

    def command(self) -> str:
        return "/status"

    def group(self) -> str:
        return "Inspect"

    def documentation(self) -> str:
        return (
            "/status [--no-untracked] - Show the REMOTE working-tree changes and whether each is already "
            "present locally (in sync / missing locally / differs locally). Example: /status"
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse("/status", arguments, [flag("--no-untracked")])
        context.require_project()
        include_untracked = not parsed.has("--no-untracked")
        details = context.connection.detailed_status(include_untracked=include_untracked)
        summary = details.summary if details else context.connection.status(include_untracked=include_untracked)
        rows = local_presence(gitcmd.repo_root(context.require_local_clone()), summary.files)
        if not rows:
            output.say(output.REMOTE, "no pending changes.")
            render_skipped(summary.skipped)
            return
        repo = summary.repository
        output.say(
            output.REMOTE,
            f"{len(rows)} pending change(s) on {repo.name!r}, branch {repo.branch or '(detached)'}"
            f" ({human_size(summary.total_size)})",
        )
        width = max(len(change.display) for change, _ in rows)

        def render(change: FileChangeSummary, presence: Presence) -> None:
            line = change_line(change)
            output.echo(f"  {line.ljust(width + 3)}  ", nl=False)
            output.secho(presence.value, fg=_COLORS[presence], dim=presence is Presence.IN_SYNC)

        if details is None:
            for change, presence in rows:
                render(change, presence)
        else:
            groups: tuple[StatusGroup, ...] = ("staged", "unstaged", "untracked", "renamed", "deleted")
            for group in groups:
                paths = set(details.groups.get(group, []))
                if paths:
                    output.echo(f"  {group.capitalize()}:")
                    for change, presence in rows:
                        if change.path in paths:
                            render(change, presence)
        render_skipped(summary.skipped)
        present = sum(1 for _, presence in rows if presence is Presence.IN_SYNC)
        if present == len(rows):
            output.say(output.LOCAL, f"all {len(rows)} already present. Nothing to pull.")
        else:
            output.say(output.LOCAL, f"{present} of {len(rows)} present. Run /pull to bring the rest.")
