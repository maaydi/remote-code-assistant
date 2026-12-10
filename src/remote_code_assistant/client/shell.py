"""Persistent interactive shell over a registry of command strategies."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

import typer

from remote_code_assistant import __version__
from remote_code_assistant.cli import output
from remote_code_assistant.cli.common import error, url_is_plaintext_remote, warn
from remote_code_assistant.client.commands import default_registry
from remote_code_assistant.client.commands.info import agent_summary, load_capabilities, transport_label
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.client.projects import choose_project, local_mappings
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
        mappings = local_mappings(settings)
        name, local = choose_project(
            projects, use=client.use, mappings=mappings, here=(client.project or Path.cwd()).expanduser(),
        )
        connection.metadata.project = name
        yield CommandContext(
            connection=connection,
            local_project=local.expanduser(),
            registry=default_registry(),
            verify_tls=client.verify_tls,
            prompts=dict(settings.prompts),
            project_paths=mappings,
            projects=list(projects),
        )


@contextmanager
def open_local_context(settings: Settings) -> Generator[CommandContext, None, None]:
    """Build a command context for a local-only operation without contacting or authenticating to a server."""
    with HttpClient("http://127.0.0.1", None) as connection:
        yield CommandContext(
            connection=connection,
            local_project=(settings.client.project or Path.cwd()).expanduser(),
            registry=default_registry(),
            prompts=dict(settings.prompts),
        )


def _is_interactive() -> bool:
    return sys.stdin.isatty()


class LineReader(Protocol):
    def start(self) -> None: ...
    def read(self, prompt: str) -> str: ...
    def close(self) -> None: ...


class PlainReader:
    """The fallback: one ``input()`` per command."""

    def start(self) -> None:
        pass

    def read(self, prompt: str) -> str:
        return input(prompt)

    def close(self) -> None:
        pass


def open_reader(context: CommandContext, *, interactive: bool, plain: bool) -> LineReader:
    """The comfortable prompt when it is installed and the terminal is interactive, else the plain one."""
    # The rich prompt needs a real terminal on both ends, not just a command-line session.
    if not interactive or plain or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return PlainReader()
    if importlib.util.find_spec("prompt_toolkit") is None:
        output.secho("  Tip: pip install 'remote-code-assistant[tui]' for history, completion and multi-line prompts.",
                     dim=True)
        return PlainReader()
    try:
        from remote_code_assistant.client.tui import TuiReader

        reader = TuiReader(context)
    except Exception as exc:  # a console prompt_toolkit cannot drive must not stop the session
        warn(f"the rich prompt is unavailable ({exc.__class__.__name__}); using the plain prompt.")
        return PlainReader()
    output.request_rich()
    return reader


def run_shell(settings: Settings, *, plain: bool = False) -> None:
    interactive = _is_interactive()
    with open_context(settings) as context:
        context.connection.health()
        url = context.connection.base_url
        output.secho(f"\n  Remote Code Assistant {__version__}", bold=True)
        output.echo(f"  Server   {url}   ({transport_label(url, context.verify_tls)})")
        several = f"   ({len(context.projects)} projects on this server; /projects lists them)" if len(context.projects) > 1 else ""
        output.echo(f"  Project  {context.project}  ->  {context.local_project}{several}")
        output.echo(f"  Agent    {agent_summary(load_capabilities(context))}")
        output.echo("\n  /help for commands, /doctor if something looks wrong.\n")
        reader = open_reader(context, interactive=interactive, plain=plain)
        reader.start()
        try:
            _loop(context, reader, interactive)
        finally:
            reader.close()
            output.request_rich(False)


def _loop(context: CommandContext, reader: LineReader, interactive: bool) -> None:
    while context.running:
        try:
            prompt = f"{context.project} > " if context.project else "> "
            line = reader.read(prompt)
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
