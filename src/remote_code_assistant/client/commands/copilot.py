"""Remote agent commands and resumable output display."""

from __future__ import annotations

import re
import time
from uuid import uuid4

import typer
from pydantic import ValidationError

from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.exceptions import ConfigurationError, ServerUnavailableError
from remote_code_assistant.models import AgentRequest


def _job_id(arguments: list[str], command: str) -> str:
    if len(arguments) != 1 or not re.fullmatch(r"[a-f0-9]{32}", arguments[0]):
        raise ConfigurationError(f"{command} requires a valid job ID")
    return arguments[0]


def _follow(context: CommandContext, job_id: str) -> None:
    offset = 0
    failures = 0
    while True:
        try:
            batch = context.connection.job_logs(job_id, offset)
            failures = 0
        except ServerUnavailableError:
            failures += 1
            if failures > 5:
                raise
            typer.echo(f"Connection interrupted; reconnecting to job {job_id}...", err=True)
            time.sleep(1)
            continue
        for line in batch.lines:
            typer.echo(line, nl=False)
        offset = batch.next_offset
        if batch.status in {"completed", "failed", "cancelled", "timeout"}:
            job = context.connection.job(job_id)
            typer.echo(f"\nJob {job.id}: {job.status}")
            if job.error:
                typer.echo(job.error, err=True)
            if job.changes is not None:
                typer.echo(f"Remote changes: {len(job.changes.files)} file(s). Use /fetch to review and apply.")
                for change in job.changes.files:
                    typer.echo(f"  {change.operation.code} {change.display}")
                for skipped in job.changes.skipped:
                    typer.echo(f"  Skipped {skipped.path}: {skipped.reason}", err=True)
                if job.change_id:
                    typer.echo(f"Snapshot: {job.change_id}")
            if job.status != "completed":
                raise typer.Exit(1)
            return
        time.sleep(0.5)


class Copilot(Command):
    def command(self) -> str:
        return "/copilot"

    def documentation(self) -> str:
        return (
            '/copilot --prompt "task" [--timeout seconds] [--model name] [--dry-run] '
            "[--idempotency-key key] - Run the remote Copilot agent."
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        values: dict[str, str] = {}
        dry_run = False
        index = 0
        while index < len(arguments):
            option = arguments[index]
            if option == "--dry-run" and not dry_run:
                dry_run = True
                index += 1
                continue
            if option not in {"--prompt", "--timeout", "--model", "--idempotency-key"} or option in values:
                raise ConfigurationError(f"unknown or duplicate /copilot option: {option}")
            if index + 1 >= len(arguments):
                raise ConfigurationError(f"{option} requires a value")
            values[option] = arguments[index + 1]
            index += 2
        if "--prompt" not in values:
            raise ConfigurationError("/copilot requires --prompt")
        try:
            timeout = int(values["--timeout"]) if "--timeout" in values else None
            request = AgentRequest(
                project=context.require_project(), prompt=values["--prompt"],
                model=values.get("--model"), timeout=timeout, dry_run=dry_run,
                idempotency_key=values.get("--idempotency-key", uuid4().hex),
            )
        except (ValueError, ValidationError) as exc:
            raise ConfigurationError(f"invalid /copilot arguments: {exc}") from exc
        typer.echo(f"Request key: {request.idempotency_key}")
        try:
            job = context.connection.execute_copilot(request)
        except ServerUnavailableError:
            typer.echo("Connection interrupted; retrying the same request key...", err=True)
            job = context.connection.execute_copilot(request)
        typer.echo(f"Job ID: {job.id}")
        _follow(context, job.id)


class Jobs(Command):
    def command(self) -> str:
        return "/jobs"

    def documentation(self) -> str:
        return "/jobs - List remote agent jobs."

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        if arguments:
            raise ConfigurationError("/jobs does not accept arguments")
        jobs = context.connection.jobs().jobs
        if not jobs:
            typer.echo("No jobs.")
        for job in jobs:
            typer.echo(f"{job.id}  {job.status}  {job.project}")


class Job(Command):
    def command(self) -> str:
        return "/job"

    def documentation(self) -> str:
        return "/job <id> - Reconnect to a job and replay its output."

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        _follow(context, _job_id(arguments, "/job"))


class Cancel(Command):
    def command(self) -> str:
        return "/cancel"

    def documentation(self) -> str:
        return "/cancel <id> - Cancel a remote job."

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        job = context.connection.cancel_job(_job_id(arguments, "/cancel"))
        message = "already finished" if job.status in {"completed", "failed", "cancelled", "timeout"} else "cancellation requested"
        typer.echo(f"Job {job.id}: {job.status}; {message}.")
