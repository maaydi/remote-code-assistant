"""Persistent interactive shell over a registry of command strategies."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import typer

from remote_code_assistant import __version__
from remote_code_assistant.cli import output
from remote_code_assistant.cli.common import error, url_is_plaintext_remote, warn
from remote_code_assistant.client.commands import default_registry
from remote_code_assistant.client.commands.info import agent_summary, load_capabilities, transport_label
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.config import Settings
from remote_code_assistant.domain.exceptions import EXIT_FAILED, ConfigurationError, RcaError
from remote_code_assistant.models import ClientMetadata


@contextmanager
def open_context(settings: Settings) -> Iterator[CommandContext]:
    client = settings.client
    if not client.server_url:
        raise ConfigurationError("server URL is not configured; use --server, RCA_SERVER_URL or rca init --server-url URL")
    if url_is_plaintext_remote(client.server_url):
        warn("connecting over plain HTTP; use HTTPS or a trusted network/SSH tunnel.")
    if not client.verify_tls:
        warn("TLS certificate verification is disabled.")
    with HttpClient(
        client.server_url, settings.token, timeout=client.timeout, verify=client.verify,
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
            verify_tls=client.verify_tls,
        )


def _is_interactive() -> bool:
    return sys.stdin.isatty()


def run_shell(settings: Settings) -> None:
    interactive = _is_interactive()
    with open_context(settings) as context:
        context.connection.health()
        url = context.connection.base_url
        output.secho(f"\n  Remote Code Assistant {__version__}", bold=True)
        output.echo(f"  Server   {url}   ({transport_label(url, context.verify_tls)})")
        output.echo(f"  Project  {context.project}  ->  {context.local_project}")
        output.echo(f"  Agent    {agent_summary(load_capabilities(context))}")
        output.echo("\n  /help for commands, /doctor if something looks wrong.\n")
        while context.running:
            try:
                prompt = f"{context.project} > " if context.project else "> "
                line = input(prompt)
                context.registry.dispatch(line, context)
            except EOFError:
                typer.echo()
                break
            except KeyboardInterrupt:
                if not interactive:
                    raise
                typer.echo("\nInterrupted. Type /exit to close the session.")
            except typer.Abort:
                if not interactive:
                    raise typer.Exit(EXIT_FAILED) from None
                typer.echo("Aborted.")
            except typer.Exit as exc:
                if not interactive:
                    raise
                typer.echo(f"Command ended (exit code {exc.exit_code}).")
            except RcaError as exc:
                if not interactive:
                    raise
                error(str(exc))
