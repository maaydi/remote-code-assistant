"""/doctor: ordered health checks with a fix for each problem (``rca doctor`` runs the same checks)."""

from __future__ import annotations

import json
from datetime import UTC
from pathlib import Path

import typer

from remote_code_assistant import __version__
from remote_code_assistant.cli import output
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import flag, parse
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.client.doctor import DoctorReport, run_checks
from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.client.projects import local_mappings
from remote_code_assistant.config import Settings
from remote_code_assistant.domain.exceptions import EXIT_FAILED

_ORDER = (("ok", "ok"), ("warn", "warning(s)"), ("fail", "failed"))


def render(report: DoctorReport, *, as_json: bool) -> None:
    """Print the report; with ``as_json`` stdout carries only the JSON document."""
    if as_json:
        output.echo(json.dumps(report.to_dict(), indent=2))
        return
    output.secho(f"Remote Code Assistant {report.client_version} - doctor", bold=True)
    width = max(len(check.title) for check in report.checks)
    for check in report.checks:
        output.secho(f"  {output.status_mark(check.status)} ", fg=output.status_color(check.status), nl=False)
        output.echo(f"{check.title.ljust(width)}  ", nl=False)
        output.secho(check.detail, dim=check.status == "skip")
        if check.hint and check.status in ("warn", "fail"):
            output.echo(f"    {' ' * width}  Fix: {check.hint}")
    counts = {status: sum(1 for c in report.checks if c.status == status) for status, _ in _ORDER}
    summary = output.separator().join(
        f"{counts[status]} {label}" for status, label in _ORDER if counts[status] or status == "ok"
    )
    output.secho(f"\n{summary}", fg=output.status_color("ok" if report.ok else "fail"))
    if report.server_started_at is not None:
        started = report.server_started_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        history = (
            "its job history is kept across restarts." if report.server_persistent_jobs
            else "its job history is cleared when it restarts."
        )
        output.echo(f"Server started {started}; {history}")


def finish(report: DoctorReport, *, as_json: bool) -> None:
    """Render, then exit 1 if any check failed (warnings do not fail)."""
    render(report, as_json=as_json)
    if not report.ok:
        raise typer.Exit(EXIT_FAILED)


def run_standalone(settings: Settings, *, as_json: bool) -> None:
    """``rca doctor``: no session exists yet, and an unreachable server is a finding, not an error."""
    options = settings.client
    connection = (
        HttpClient(options.server_url, settings.token, timeout=options.timeout, verify=options.verify)
        if options.server_url else None
    )
    try:
        report = run_checks(
            client=connection, server_url=options.server_url, verify_tls=options.verify_tls,
            local_project=(options.project or Path.cwd()).expanduser(), client_version=__version__,
            use=options.use, mappings=local_mappings(settings),
        )
    finally:
        if connection is not None:
            connection.close()
    finish(report, as_json=as_json)


class Doctor(Command):
    def command(self) -> str:
        return "/doctor"

    def group(self) -> str:
        return "Session"

    def documentation(self) -> str:
        return (
            "/doctor [--json] - Check the connection, token, TLS, versions, local Git and the server's agent, "
            "with a fix for each problem. Example: /doctor"
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse("/doctor", arguments, [flag("--json")])
        report = run_checks(
            client=context.connection, server_url=context.connection.base_url,
            verify_tls=context.verify_tls, local_project=context.local_project,
        )
        finish(report, as_json=parsed.has("--json"))
