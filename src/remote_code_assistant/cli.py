"""Remote Code Assistant entry point and scriptable Git commands."""

from __future__ import annotations

from pathlib import Path
from shlex import quote
from typing import Annotated

import typer
from pydantic import ValidationError

from git_sync.cli.common import handle_errors, mask_secret
from git_sync.config.settings import render_toml
from git_sync.domain.exceptions import ConfigurationError
from git_sync.security.authentication import generate_token
from remote_code_assistant import __version__
from remote_code_assistant.client.commands.change_directory import ChangeDirectory
from remote_code_assistant.client.shell import open_context, run_shell
from remote_code_assistant.config import LOCAL_CONFIG_NAME, Settings, load_settings, user_config_path, write_settings
from remote_code_assistant.server.cli import server

app = typer.Typer(
    name="remote-code-assistant",
    help="Remote Code Assistant: interactive, safe Git synchronization.",
    invoke_without_command=True,
    no_args_is_help=False,
    add_completion=False,
)
app.command("server")(server)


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
        run_shell(load_settings(config, ctx.obj["overrides"]))


@app.command("init")
@handle_errors
def init(
    path: Annotated[Path | None, typer.Option("--path")] = None,
    local: Annotated[bool, typer.Option("--local", help="Write configuration in the current directory.")] = False,
    server_url: Annotated[str | None, typer.Option("--server-url")] = None,
    project: Annotated[Path | None, typer.Option("--project", "-p", help="Project path on this machine.")] = None,
    host: Annotated[str, typer.Option()] = "127.0.0.1",
    port: Annotated[int, typer.Option()] = 8765,
    token: Annotated[str | None, typer.Option(help="Token to store; otherwise generate one.")] = None,
    force: Annotated[bool, typer.Option("--force")] = False,
) -> None:
    """Create configuration. Use the same token on the server and client."""
    if path and local:
        raise ConfigurationError("--path and --local are mutually exclusive")
    target = path or (Path.cwd() / LOCAL_CONFIG_NAME if local else user_config_path())
    if target.exists() and not force:
        raise ConfigurationError(f"{target} already exists (use --force to overwrite)")
    secret = token or generate_token()
    root = project.expanduser().resolve() if project else None
    try:
        settings = Settings.model_validate({
            "server": {"host": host, "port": port, "project": root},
            "client": {"server_url": server_url, "project": root},
            "security": {"token": secret},
        })
    except ValidationError as exc:
        raise ConfigurationError(f"invalid configuration: {exc}") from exc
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
    settings = load_settings(ctx.obj["config"], ctx.obj["overrides"])
    with open_context(settings) as context:
        context.registry.dispatch("/projects", context)


def _selected_command(ctx: typer.Context, remote_project: str, line: str) -> None:
    settings = load_settings(ctx.obj["config"], ctx.obj["overrides"])
    with open_context(settings) as context:
        ChangeDirectory().execute(context, [remote_project])
        context.registry.dispatch(line, context)


@app.command("status")
@handle_errors
def status(
    ctx: typer.Context,
    remote_project: Annotated[str, typer.Argument(help="Project name from rca projects.")],
    untracked: Annotated[bool, typer.Option("--untracked/--no-untracked")] = True,
) -> None:
    """Show remote changes without modifying local files."""
    _selected_command(ctx, remote_project, "/status" + ("" if untracked else " --no-untracked"))


@app.command("fetch")
@handle_errors
def fetch(
    ctx: typer.Context,
    remote_project: Annotated[str, typer.Argument(help="Project name from rca projects.")],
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


@app.command("config")
@handle_errors
def config_show(
    ctx: typer.Context,
    show_token: Annotated[bool, typer.Option("--show-token")] = False,
) -> None:
    """Show effective configuration, masking the token by default."""
    settings = load_settings(ctx.obj["config"], ctx.obj["overrides"])
    data = settings.model_dump(mode="json", by_alias=True)
    data["security"]["token"] = settings.token if show_token else mask_secret(settings.token)
    typer.echo(f"# Configuration file: {settings.config_file or '(none found)'}")
    typer.echo(render_toml(data))


def run() -> None:
    app()
