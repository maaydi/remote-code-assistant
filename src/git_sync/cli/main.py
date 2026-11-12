"""Entry point of the `git-sync` command line."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from git_sync import __version__
from git_sync.cli.common import handle_errors, mask_secret
from git_sync.cli.consumer import consumer_app, pull, status
from git_sync.cli.producer import producer
from git_sync.config.settings import (
    LOCAL_CONFIG_NAME,
    load_settings,
    render_toml,
    update_config_file,
    user_config_path,
)
from git_sync.domain.exceptions import ConfigurationError
from git_sync.security.authentication import generate_token

app = typer.Typer(
    name="git-sync",
    help="Transfer uncommitted Git changes from a remote test machine to your development machine.",
    no_args_is_help=True,
    add_completion=False,
)
config_app = typer.Typer(help="Inspect configuration.", no_args_is_help=True)

app.command("producer")(producer)
app.add_typer(consumer_app, name="consumer")
app.command("pull")(pull)
app.command("status")(status)
app.add_typer(config_app, name="config")


def _version(value: bool) -> None:
    if value:
        typer.echo(f"git-sync {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[bool, typer.Option("--version", callback=_version, is_eager=True, help="Show version.")] = False,
) -> None:
    """git-sync — explicit, safe, one-shot synchronisation of a Git working tree."""


@config_app.command("show")
@handle_errors
def config_show(
    config: Annotated[Path | None, typer.Option("--config", "-c", help="Configuration file.")] = None,
    show_token: Annotated[bool, typer.Option("--show-token", help="Print the token unmasked.")] = False,
) -> None:
    """Display the effective configuration (file + environment + defaults)."""
    settings = load_settings(config)
    data = settings.model_dump(mode="json")
    data["security"]["token"] = settings.token if show_token else mask_secret(settings.token)
    typer.echo(f"# Configuration file: {settings.config_file or '(none found)'}")
    typer.echo(f"# User configuration path: {user_config_path()}")
    typer.echo("# Precedence: command-line > environment (GIT_SYNC_*) > file > defaults\n")
    typer.echo(render_toml({k: {kk: vv for kk, vv in v.items()} for k, v in data.items()}))


@app.command("init")
@handle_errors
def init(
    path: Annotated[Path | None, typer.Option("--path", help="Where to write the file (default: user config file).")] = None,
    local: Annotated[bool, typer.Option("--local", help=f"Write ./{LOCAL_CONFIG_NAME} instead of the user config file.")] = False,
    producer_url: Annotated[str | None, typer.Option("--producer-url", help="Producer URL used by the consumer.")] = None,
    project: Annotated[Path | None, typer.Option("--project", help="Project path for this machine.")] = None,
    host: Annotated[str, typer.Option(help="Producer bind address.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Producer port.")] = 8765,
    token: Annotated[str | None, typer.Option(help="Token to store (default: generate a new one).")] = None,
    force: Annotated[bool, typer.Option("--force", help="Overwrite an existing file.")] = False,
) -> None:
    """Create a configuration file with a freshly generated token."""
    target = path or (Path.cwd() / LOCAL_CONFIG_NAME if local else user_config_path())
    if target.exists() and not force:
        raise ConfigurationError(f"{target} already exists (use --force to overwrite)")
    if target.exists():
        target.unlink()
    secret = token or generate_token()
    project_str = str(project.expanduser().resolve()) if project else None
    update_config_file(
        target,
        {
            "producer": {"host": host, "port": port, "project": project_str},
            "consumer": {"producer_url": producer_url, "project": project_str},
            "security": {"token": secret},
        },
    )
    typer.secho(f"Wrote {target}", fg=typer.colors.GREEN)
    typer.echo("Use the same token on the producer and the consumer machine:")
    typer.secho(f"    {secret}", bold=True)


def run() -> None:
    app()
