"""Remote Code Assistant entry point and scriptable Git commands."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from shlex import join, quote
from typing import Annotated, Any

import typer

from remote_code_assistant import __version__
from remote_code_assistant.cli.common import handle_errors, mask_secret, report_deprecations
from remote_code_assistant.client.shell import open_context, run_shell
from remote_code_assistant.config import (
    LOCAL_CONFIG_NAME,
    Settings,
    load_settings,
    render_toml,
    user_config_path,
    write_settings,
)
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.security.authentication import generate_token
from remote_code_assistant.server.cli import server

app = typer.Typer(
    name="remote-code-assistant",
    help="Remote Code Assistant: interactive, safe Git synchronization.",
    invoke_without_command=True,
    no_args_is_help=False,
    add_completion=False,
)
app.command("server")(server)


def _load(
    config: Path | None, overrides: Mapping[str, Mapping[str, Any]], seen: set[str] | None = None,
) -> Settings:
    settings = load_settings(config, overrides)
    report_deprecations(settings, seen)
    return settings


def _version(value: bool) -> None:
    if value:
        typer.echo(f"remote-code-assistant {__version__}")
        raise typer.Exit()


@app.callback()
@handle_errors
def main(
    ctx: typer.Context,
    version: Annotated[bool, typer.Option("--version", callback=_version, is_eager=True)] = False,
    config: Annotated[Path | None, typer.Option("--config", "-c", help="Configuration file.")] = None,
    server_url: Annotated[str | None, typer.Option("--server", help="Remote server URL.")] = None,
    project: Annotated[Path | None, typer.Option("--project", "-p", help="Corresponding local Git repository.")] = None,
    token: Annotated[str | None, typer.Option(help="Shared token; prefer RCA_TOKEN.")] = None,
    ca_cert: Annotated[Path | None, typer.Option("--ca-cert")] = None,
    insecure: Annotated[bool, typer.Option("--insecure", help="Disable TLS verification.")] = False,
    timeout: Annotated[float | None, typer.Option()] = None,
) -> None:
    ctx.obj = {
        "config": config,
        "overrides": {
            "client": {
                "server_url": server_url, "project": project, "ca_cert": ca_cert,
                "verify_tls": False if insecure else None, "timeout": timeout,
            },
            "security": {"token": token},
        },
    }
    if ctx.invoked_subcommand is None:
        run_shell(_load(config, ctx.obj["overrides"]))


@app.command("init")
@handle_errors
def init(
    ctx: typer.Context,
    path: Annotated[Path | None, typer.Option("--path")] = None,
    local: Annotated[bool, typer.Option("--local", help="Write configuration in the current directory.")] = False,
    server_url: Annotated[str | None, typer.Option("--server-url")] = None,
    project: Annotated[Path | None, typer.Option("--project", "-p", help="Project path on this machine.")] = None,
    host: Annotated[str, typer.Option()] = "127.0.0.1",
    port: Annotated[int, typer.Option()] = 8765,
    token: Annotated[str | None, typer.Option(help="Shared server token; generated only for server setup.")] = None,
    force: Annotated[bool, typer.Option("--force")] = False,
) -> None:
    """Create configuration. Use the same token on the server and client."""
    if path and local:
        raise ConfigurationError("--path and --local are mutually exclusive")
    target = path or (Path.cwd() / LOCAL_CONFIG_NAME if local else user_config_path())
    if target.exists() and not force:
        raise ConfigurationError(f"{target} already exists (use --force to overwrite)")
    seen: set[str] = set()
    settings = _load(ctx.obj["config"], ctx.obj["overrides"], seen)
    root = project.expanduser().resolve() if project else None
    client_url = server_url or settings.client.server_url
    secret = token or settings.token
    if client_url:
        if not secret:
            raise ConfigurationError("server token is not configured; use --token or RCA_TOKEN")
        settings = _load(ctx.obj["config"], {
            **ctx.obj["overrides"],
            "client": {
                **ctx.obj["overrides"]["client"],
                "server_url": client_url,
                "project": gitcmd.repo_root(root or settings.client.project or Path.cwd()),
            },
            "security": {"token": secret},
        }, seen)
        with open_context(settings) as context:
            typer.echo(f"Remote project: {context.require_project()}")
            typer.echo(f"Local project: {context.local_project}")
    else:
        secret = secret or generate_token()
        settings = _load(ctx.obj["config"], {
            **ctx.obj["overrides"],
            "server": {"host": host, "port": port, "project": root},
            "security": {"token": secret},
        }, seen)
    write_settings(target, settings)
    typer.secho(f"Wrote {target}", fg=typer.colors.GREEN)
    typer.echo("Use the same token on both machines (POSIX shell):")
    typer.echo(f"  export RCA_TOKEN={quote(secret)}")
    typer.echo("PowerShell:")
    escaped = secret.replace("'", "''")
    typer.echo(f"  $env:RCA_TOKEN = '{escaped}'")


@app.command("projects")
@handle_errors
def projects(ctx: typer.Context) -> None:
    """List the project exposed by the server."""
    settings = _load(ctx.obj["config"], ctx.obj["overrides"])
    with open_context(settings) as context:
        context.registry.dispatch("/projects", context)


def _selected_command(ctx: typer.Context, remote_project: str | None, line: str) -> None:
    settings = _load(ctx.obj["config"], ctx.obj["overrides"])
    with open_context(settings) as context:
        if remote_project is not None and remote_project != context.require_project():
            raise ConfigurationError(f"unknown remote project {remote_project!r}; use rca projects")
        context.registry.dispatch(line, context)


@app.command("status")
@handle_errors
def status(
    ctx: typer.Context,
    remote_project: Annotated[str | None, typer.Argument(help="Optional name; defaults to the server's project.")] = None,
    untracked: Annotated[bool, typer.Option("--untracked/--no-untracked")] = True,
) -> None:
    """Show remote changes without modifying local files."""
    _selected_command(ctx, remote_project, "/status" + ("" if untracked else " --no-untracked"))


@app.command("fetch")
@handle_errors
def fetch(
    ctx: typer.Context,
    remote_project: Annotated[str | None, typer.Argument(help="Optional name; defaults to the server's project.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
    force: Annotated[bool, typer.Option("--force")] = False,
    skip_conflicts: Annotated[bool, typer.Option("--skip-conflicts")] = False,
    untracked: Annotated[bool, typer.Option("--untracked/--no-untracked")] = True,
) -> None:
    """Preview and apply changes using the same strategy as /fetch."""
    flags = [
        flag for flag, enabled in (
            ("--dry-run", dry_run), ("--yes", yes), ("--force", force),
            ("--skip-conflicts", skip_conflicts), ("--no-untracked", not untracked),
        ) if enabled
    ]
    _selected_command(ctx, remote_project, " ".join(["/fetch", *flags]))


@app.command("commit")
@handle_errors
def commit(
    ctx: typer.Context,
    message: Annotated[str, typer.Option("--message", "-m", help="Commit message.")],
    remote_project: Annotated[str | None, typer.Argument(help="Optional name; defaults to the server's project.")] = None,
    author: Annotated[str | None, typer.Option("--author", help='Commit identity, "Name <email>".')] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
) -> None:
    """Commit already fetched remote changes in the server repository (no push)."""
    args = ["/commit", "--message", message]
    if author is not None:
        args.extend(("--author", author))
    if yes:
        args.append("--yes")
    _selected_command(ctx, remote_project, join(args))


@app.command("copilot")
@handle_errors
def copilot(
    ctx: typer.Context,
    prompt: Annotated[str, typer.Option("--prompt", help="Task for the remote agent.")],
    remote_project: Annotated[str | None, typer.Option("--project")] = None,
    timeout: Annotated[int | None, typer.Option("--timeout")] = None,
    model: Annotated[str | None, typer.Option("--model")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    idempotency_key: Annotated[str | None, typer.Option("--idempotency-key")] = None,
) -> None:
    """Run Copilot in the remote server's isolated workspace."""
    args = ["/copilot", "--prompt", prompt]
    for option, value in (("--timeout", timeout), ("--model", model), ("--idempotency-key", idempotency_key)):
        if value is not None:
            args.extend((option, str(value)))
    if dry_run:
        args.append("--dry-run")
    _selected_command(ctx, remote_project, join(args))


@app.command("jobs")
@handle_errors
def jobs(ctx: typer.Context) -> None:
    """List remote agent jobs."""
    _selected_command(ctx, None, "/jobs")


@app.command("job")
@handle_errors
def job(ctx: typer.Context, job_id: str) -> None:
    """Reconnect to a remote job."""
    _selected_command(ctx, None, join(["/job", job_id]))


@app.command("cancel")
@handle_errors
def cancel(ctx: typer.Context, job_id: str) -> None:
    """Request cancellation of a remote job."""
    _selected_command(ctx, None, join(["/cancel", job_id]))


@app.command("config")
@handle_errors
def config_show(
    ctx: typer.Context,
    show_token: Annotated[bool, typer.Option("--show-token")] = False,
) -> None:
    """Show effective configuration, masking the token by default."""
    settings = _load(ctx.obj["config"], ctx.obj["overrides"])
    data = settings.model_dump(mode="json")
    data["security"]["token"] = settings.token if show_token else mask_secret(settings.token)
    typer.echo(f"# Configuration file: {settings.config_file or '(none found)'}")
    typer.echo(render_toml(data))


def run() -> None:
    app()
