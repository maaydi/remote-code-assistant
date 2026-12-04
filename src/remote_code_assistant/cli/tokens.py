"""``rca token``: manage the named, scoped tokens of a server (run on the server machine)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from remote_code_assistant.cli.common import handle_errors
from remote_code_assistant.config import load_settings
from remote_code_assistant.config.paths import config_home
from remote_code_assistant.security import tokens

tokens_app = typer.Typer(
    name="token", add_completion=False, no_args_is_help=True,
    help="Manage named, scoped server tokens (read, run, checkpoint). Run this on the server machine.",
)

FileOption = Annotated[
    Path | None,
    typer.Option("--file", "-f", help="Token file (default: security.tokens_file, else next to the user config)."),
]


def _path(ctx: typer.Context, file: Path | None) -> tuple[Path, bool]:
    """The token file to use and whether the server configuration already points at it."""
    if file is not None:
        return file.expanduser(), False
    parent = ctx.find_root().obj or {}
    configured = load_settings(parent.get("config")).security.tokens_file
    if configured is not None:
        return configured.expanduser(), True
    return config_home() / "remote-code-assistant" / "tokens.json", False


def _reveal(name: str, secret: str, path: Path, configured: bool, scopes: str) -> None:
    typer.echo(f"Token {name!r} ({scopes}). It is shown only now; store it safely:\n")
    typer.secho(f"    {secret}\n", bold=True)
    typer.echo(f"Client (POSIX):      export RCA_TOKEN={secret}")
    typer.echo(f"Client (PowerShell): $env:RCA_TOKEN = '{secret}'")
    if not configured:
        typer.echo(f'\nTell the server to use it: [security] tokens_file = "{path}"  (or --tokens-file).')
    typer.echo("A running server picks the change up within a second; no restart needed.")


@tokens_app.command("create")
@handle_errors
def create(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Who or what uses the token, e.g. laptop or ci.")],
    scopes: Annotated[str, typer.Option("--scopes", help="Comma-separated: read, run, checkpoint.")] = tokens.READ,
    file: FileOption = None,
) -> None:
    """Create a token. Only its SHA-256 digest is stored."""
    path, configured = _path(ctx, file)
    secret = tokens.create_token(path, name, scopes)
    _reveal(name, secret, path, configured, ", ".join(tokens.parse_scopes(scopes)))


@tokens_app.command("rotate")
@handle_errors
def rotate(ctx: typer.Context, name: str, file: FileOption = None) -> None:
    """Replace a token's secret, keeping its name and scopes. The old secret stops working at once."""
    path, configured = _path(ctx, file)
    secret = tokens.rotate_token(path, name)
    scopes = next(record.scopes for record in tokens.read_records(path) if record.name == name)
    _reveal(name, secret, path, configured, ", ".join(scopes))


@tokens_app.command("revoke")
@handle_errors
def revoke(ctx: typer.Context, name: str, file: FileOption = None) -> None:
    """Delete a token; requests using it are rejected from then on."""
    path, _ = _path(ctx, file)
    tokens.revoke_token(path, name)
    typer.echo(f"Revoked {name!r}.")


@tokens_app.command("list")
@handle_errors
def list_tokens(ctx: typer.Context, file: FileOption = None) -> None:
    """List token names, scopes and creation time (never the secrets)."""
    path, _ = _path(ctx, file)
    records = tokens.read_records(path)
    if not records:
        typer.echo(f"No tokens in {path}.")
        return
    width = max(len(record.name) for record in records)
    for record in records:
        typer.echo(f"  {record.name.ljust(width)}  {','.join(record.scopes):<22}  {record.created_at}")
