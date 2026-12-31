"""Inspecting and following remote agent jobs: /jobs, /logs, /cancel (and the shared follow loop)."""

from __future__ import annotations

import re
import time
from collections import Counter
from datetime import UTC, datetime
from typing import Any

import typer

from remote_code_assistant.cli import output
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import flag, parse
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.enums import FileOperation
from remote_code_assistant.domain.exceptions import (
    EXIT_FAILED,
    EXIT_JOB_CANCELLED,
    EXIT_JOB_FAILED,
    EXIT_JOB_TIMEOUT,
    AuthenticationError,
    ConfigurationError,
    ServerError,
    ServerUnavailableError,
)
from remote_code_assistant.models import JobResponse

TERMINAL = {"completed", "failed", "cancelled", "timeout"}
_EXIT_CODES = {"failed": EXIT_JOB_FAILED, "timeout": EXIT_JOB_TIMEOUT, "cancelled": EXIT_JOB_CANCELLED}
_FULL_ID = re.compile(r"[a-f0-9]{32}")
_ID_PREFIX = re.compile(r"[a-f0-9]{4,31}")
_SHORT = 12  # characters of a job id shown in lists; any unique prefix of 4+ is accepted back


def short_id(job_id: str) -> str:
    return job_id[:_SHORT]


def resolve_job_id(context: CommandContext, text: str, command: str) -> str:
    """Accept a full job ID or a unique prefix of at least 4 hex characters, as /jobs prints them."""
    if _FULL_ID.fullmatch(text):
        return text
    if not _ID_PREFIX.fullmatch(text):
        raise ConfigurationError(f"{command} requires a job ID (see /jobs)")
    matches = [job.id for job in context.connection.jobs().jobs if job.id.startswith(text)]
    if not matches:
        raise ConfigurationError(f"no job matches {text!r}; /jobs lists the jobs on the server")
    if len(matches) > 1:
        raise ConfigurationError(f"{text!r} matches {len(matches)} jobs; use more characters")
    return matches[0]


# ------------------------------------------------------------------ rendering
def _age(moment: datetime | None) -> str:
    if moment is None:
        return "-"
    seconds = max(0, int((datetime.now(UTC) - moment).total_seconds()))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return f"{seconds}s ago"


def _timestamp(moment: datetime | None) -> str:
    return "-" if moment is None else moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def change_counts(job: JobResponse) -> str | None:
    """``3 modified, 2 added, 0 deleted`` (renamed/copied only when present); None without a snapshot."""
    if job.changes is None:
        return None
    counts = Counter(change.operation for change in job.changes.files)
    parts = [f"{counts[op]} {op.value}" for op in (FileOperation.MODIFIED, FileOperation.ADDED, FileOperation.DELETED)]
    parts += [f"{counts[op]} {op.value}" for op in (FileOperation.RENAMED, FileOperation.COPIED) if counts[op]]
    return ", ".join(parts)


def report_job(job: JobResponse) -> None:
    """One closing line for a finished job, plus what to do next."""
    words = {"completed": "completed", "failed": "failed", "cancelled": "cancelled", "timeout": "timed out"}
    parts = [words[job.status]]
    counts = change_counts(job)
    if counts:
        parts.append(counts)
    if job.change_id:
        parts.append(f"snapshot {job.change_id[:8]}")
    color = typer.colors.GREEN if job.status == "completed" else typer.colors.RED
    output.say(output.REMOTE, output.separator().join(parts), fg=color, err=job.status != "completed")
    if job.error:
        output.secho(job.error, err=True)
    if job.changes is not None:
        for skipped in job.changes.skipped:
            output.secho(f"  Skipped {skipped.path}: {skipped.reason}", err=True)
        if job.changes.files:
            output.echo("Next: /pull" if job.status == "completed" else "Next: /status")


class _Output:
    """What has been printed of a job's log, so a resumed stream continues where it stopped."""

    def __init__(self) -> None:
        self.offset = 0
        self.ended_with_newline = True

    def write(self, text: str) -> None:
        if text:
            output.echo(text, nl=False)
            self.ended_with_newline = text.endswith("\n")


def _stream(context: CommandContext, job_id: str, printed: _Output) -> bool:
    """Follow the job over Server-Sent Events. True: it ended; False: use polling instead.

    A dropped connection resumes from the last offset received (``Last-Event-ID``), five times in a row at most.
    """
    failures = 0
    while True:
        try:
            for event in context.connection.stream_job(job_id, printed.offset):
                failures = 0
                printed.offset = int(event.data.get("next_offset", printed.offset))
                if event.name == "log":
                    printed.write(str(event.data.get("text", "")))
                elif event.name == "end":
                    return True
            failures += 1  # the server closed the stream without an end event
            if failures > 5:
                return False
        except AuthenticationError:
            raise
        except ServerUnavailableError:
            failures += 1
            if failures > 5:
                raise
            output.echo(f"Connection interrupted; reconnecting to job {short_id(job_id)}...", err=True)
            time.sleep(1)
        except ServerError:
            return False  # no stream here (older server, disabled agent, odd proxy): polling still works


def _poll(context: CommandContext, job_id: str, printed: _Output) -> None:
    failures = 0
    while True:
        try:
            batch = context.connection.job_logs(job_id, printed.offset)
            failures = 0
        except ServerUnavailableError:
            failures += 1
            if failures > 5:
                raise
            output.echo(f"Connection interrupted; reconnecting to job {short_id(job_id)}...", err=True)
            time.sleep(1)
            continue
        for line in batch.lines:
            printed.write(line)
        printed.offset = batch.next_offset
        if batch.status in TERMINAL:
            return
        time.sleep(0.5)


def follow_job(
    context: CommandContext, job_id: str, *, raise_on_failure: bool = True, poll: bool = False,
) -> None:
    """Show a job's output from offset 0 until it ends, then its outcome. Survives dropped connections.

    Uses Server-Sent Events when the server offers them and polling otherwise (or with ``poll=True``).
    """
    printed = _Output()
    try:
        if poll or not _stream(context, job_id, printed):
            _poll(context, job_id, printed)
        job = context.connection.job(job_id)
        if not printed.ended_with_newline:
            output.echo()
        report_job(job)
        if raise_on_failure and job.status != "completed":
            raise typer.Exit(_EXIT_CODES.get(job.status, EXIT_FAILED))
    except KeyboardInterrupt:
        output.echo(f"\nStopped following; the job keeps running. Resume: /logs {short_id(job_id)} --follow", err=True)
        raise


_STATUS_STYLES = {"completed": "green", "running": "cyan", "pending": "yellow", "failed": "red",
                  "timeout": "red", "cancelled": "yellow"}


def _jobs_table(console: Any, jobs: list[JobResponse]) -> None:
    from rich.table import Table

    table = Table(box=None, pad_edge=False, header_style="bold")
    for heading in ("ID", "STATUS", "AGE", "AGENT", "FILES"):
        table.add_column(heading)
    for job in jobs:
        style = _STATUS_STYLES.get(job.status, "")
        table.add_row(
            short_id(job.id), f"[{style}]{job.status}[/]", _age(job.created_at), job.agent,
            str(len(job.changes.files) if job.changes else 0),
        )
    console.print(table)


# ------------------------------------------------------------------- commands
class Jobs(Command):
    def command(self) -> str:
        return "/jobs"

    def group(self) -> str:
        return "Inspect"

    def completes(self) -> str | None:
        return "job"

    def documentation(self) -> str:
        return (
            "/jobs [id] - List the agent jobs on the server, or show one job's details "
            "(history is cleared when the server restarts). Example: /jobs 4f2a91c0"
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse("/jobs", arguments, positionals=1)
        context.require_project()  # jobs belong to a project
        if parsed.positionals:
            job = context.connection.job(resolve_job_id(context, parsed.positionals[0], "/jobs"))
            self._details(job)
            return
        jobs = context.connection.jobs().jobs
        capabilities = context.capabilities  # already fetched by the banner; no extra request here
        if capabilities is not None and capabilities.persistent_jobs:
            note = f"history is kept across restarts for {capabilities.retention_days} days"
        else:
            note = "history is cleared when the server restarts"
        if not jobs:
            output.say(output.REMOTE, f"no jobs ({note}).")
            return
        output.say(output.REMOTE, f"{len(jobs)} job(s) ({note}):")
        console = output.rich_console()
        if console is not None:
            _jobs_table(console, jobs)
            return
        for job in jobs:
            files = len(job.changes.files) if job.changes else 0
            output.echo(
                f"  {short_id(job.id)}  {job.status:<9}  {_age(job.created_at):<8}  {job.agent:<8}  {files} file(s)"
            )

    @staticmethod
    def _details(job: JobResponse) -> None:
        output.say(output.REMOTE, f"job {job.id}")
        rows = [
            ("status", job.status),
            ("agent", f"{job.agent} {job.version}" if job.version else job.agent),
            ("exit code", "-" if job.exit_code is None else str(job.exit_code)),
            ("started", f"{_timestamp(job.created_at)}  ({_age(job.created_at)})"),
            ("finished", _timestamp(job.finished_at)),
            ("snapshot", job.change_id or "-"),
        ]
        for label, value in rows:
            output.echo(f"  {label:<10}{value}")
        if job.error:
            output.echo(f"  {'error':<10}{job.error}")
        if job.changes is not None:
            counts = change_counts(job)
            output.echo(f"  {'changed':<10}{len(job.changes.files)} file(s): {counts}")
            for change in job.changes.files:
                output.echo(f"    {change.operation.code}  {change.display}")


class Logs(Command):
    def command(self) -> str:
        return "/logs"

    def group(self) -> str:
        return "Inspect"

    def completes(self) -> str | None:
        return "job"

    def documentation(self) -> str:
        return (
            "/logs <id> [--follow [--poll]] - Replay a job's output from the start; --follow keeps streaming until "
            "the job ends and survives reconnects (--poll: plain polling instead of a live stream). "
            "Example: /logs 4f2a91c0 --follow"
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse("/logs", arguments, [flag("--follow"), flag("--poll")], positionals=1)
        context.require_project()  # jobs belong to a project
        if not parsed.positionals:
            raise ConfigurationError("/logs requires a job ID (see /jobs)")
        if parsed.has("--poll") and not parsed.has("--follow"):
            raise ConfigurationError("--poll only applies together with --follow")
        job_id = resolve_job_id(context, parsed.positionals[0], "/logs")
        if parsed.has("--follow"):
            follow_job(context, job_id, poll=parsed.has("--poll"))
            return
        batch = context.connection.job_logs(job_id, 0)
        for line in batch.lines:
            output.echo(line, nl=False)
        if batch.status in TERMINAL:
            if batch.lines and not batch.lines[-1].endswith("\n"):
                output.echo()
            report_job(context.connection.job(job_id))
        else:
            output.say(output.REMOTE, f"job is {batch.status}; use /logs {short_id(job_id)} --follow to keep streaming.")


class Cancel(Command):
    def command(self) -> str:
        return "/cancel"

    def group(self) -> str:
        return "Run"

    def completes(self) -> str | None:
        return "job"

    def documentation(self) -> str:
        return "/cancel <id> - Ask the server to stop a running job. Example: /cancel 4f2a91c0"

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse("/cancel", arguments, positionals=1)
        context.require_project()  # jobs belong to a project
        if not parsed.positionals:
            raise ConfigurationError("/cancel requires a job ID (see /jobs)")
        job = context.connection.cancel_job(resolve_job_id(context, parsed.positionals[0], "/cancel"))
        note = "already finished" if job.status in TERMINAL else "cancellation requested"
        output.say(output.REMOTE, f"job {short_id(job.id)}: {job.status}; {note}.")
