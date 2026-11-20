"""Persistent interactive shell over a registry of command strategies."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import typer

from git_sync.cli.common import error, url_is_plaintext_remote, warn
from git_sync.domain.exceptions import ConfigurationError, GitSyncError
from remote_code_assistant import __version__
from remote_code_assistant.client.commands import default_registry
from remote_code_assistant.client.connection import ServerClient
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.config import Settings
from remote_code_assistant.models import ClientMetadata


@contextmanager
def open_context(settings: Settings) -> Iterator[CommandContext]:
    client = settings.client
    if not client.producer_url:
        raise ConfigurationError("server URL is not configured; use --server, RCA_SERVER_URL or rca init --server-url URL")
    if url_is_plaintext_remote(client.producer_url):
        warn("connecting over plain HTTP; use HTTPS or a trusted network/SSH tunnel.")
    if not client.verify_tls:
        warn("TLS certificate verification is disabled.")
    verify: bool | str = str(client.ca_cert) if client.ca_cert else client.verify_tls
    with ServerClient(
        client.producer_url, settings.token, timeout=client.timeout, verify=verify,
        metadata=ClientMetadata(),
    ) as connection:
        projects = connection.projects().projects
        if len(projects) != 1:
            raise ConfigurationError("the server must expose exactly one project")
        connection.metadata.project = projects[0]
        yield CommandContext(
            connection=connection,
            local_project=(client.project or Path.cwd()).expanduser(),
            registry=default_registry(),
        )


def run_shell(settings: Settings) -> None:
    with open_context(settings) as context:
        context.connection.health()
        typer.secho(f"Remote Code Assistant {__version__}", bold=True)
        typer.echo(f"Connected to: {context.connection.base_url}")
        typer.echo(f"Remote project: {context.project}")
        typer.echo(f"Local project: {context.local_project}")
        typer.echo("Type /help to see available commands.\n")
        while context.running:
            try:
                prompt = f"{context.project} > " if context.project else "> "
                line = input(prompt)
                context.registry.dispatch(line, context)
            except EOFError:
                typer.echo()
                break
            except KeyboardInterrupt:
                typer.echo("\nInterrupted. Type /exit to close the session.")
            except typer.Abort:
                typer.echo("Aborted.")
            except typer.Exit as exc:
                typer.echo(f"Command ended (exit code {exc.exit_code}).")
            except GitSyncError as exc:
                error(str(exc))
