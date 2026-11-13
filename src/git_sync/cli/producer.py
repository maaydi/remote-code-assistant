"""`git-sync producer` command."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer
import uvicorn
from fastapi import FastAPI

from git_sync import gitcmd
from git_sync.cli.common import handle_errors, is_loopback, warn
from git_sync.config.settings import Settings, load_settings
from git_sync.domain.exceptions import ConfigurationError
from git_sync.producer.server import create_app
from git_sync.producer.service import ProducerService
from git_sync.security.authentication import MIN_TOKEN_LENGTH, generate_token


@handle_errors
def producer(
    project: Annotated[Path | None, typer.Option("--project", "-p", help="Repository to expose (default: current directory).")] = None,
    host: Annotated[str | None, typer.Option(help="Interface to bind (default 127.0.0.1). Use 0.0.0.0 to accept remote consumers.")] = None,
    port: Annotated[int | None, typer.Option(help="TCP port (default 8765).")] = None,
    token: Annotated[str | None, typer.Option(help="Shared bearer token. Prefer GIT_SYNC_TOKEN or the config file.")] = None,
    config: Annotated[Path | None, typer.Option("--config", "-c", help="Configuration file.")] = None,
    tls_cert: Annotated[Path | None, typer.Option(help="TLS certificate (PEM) to serve HTTPS.")] = None,
    tls_key: Annotated[Path | None, typer.Option(help="TLS private key (PEM).")] = None,
    max_request_bytes: Annotated[int | None, typer.Option(help="Maximum accepted request body size.")] = None,
    max_file_bytes: Annotated[int | None, typer.Option(help="Files larger than this are skipped.")] = None,
    max_total_bytes: Annotated[int | None, typer.Option(help="Maximum total size of a change set.")] = None,
    log_level: Annotated[str, typer.Option(help="debug, info, warning or error.")] = "info",
) -> None:
    """Run the producer HTTP server on the machine that holds the changes."""
    settings = load_settings(
        config,
        {
            "producer": {
                "project": project, "host": host, "port": port, "tls_cert": tls_cert, "tls_key": tls_key,
                "max_request_bytes": max_request_bytes, "max_file_bytes": max_file_bytes,
                "max_total_bytes": max_total_bytes,
            },
            "security": {"token": token},
        },
    )
    serve(settings, log_level)


def serve(
    settings: Settings,
    log_level: str = "info",
    *,
    app_factory: Callable[..., FastAPI] = create_app,
    label: str = "git-sync producer",
    token_env: str = "GIT_SYNC_TOKEN",
) -> None:
    """Shared server startup, preserving transport and token safety checks."""
    ps = settings.producer
    root = gitcmd.repo_root(ps.project or Path.cwd())
    if bool(ps.tls_cert) != bool(ps.tls_key):
        raise ConfigurationError("--tls-cert and --tls-key must be provided together")

    secret = settings.token
    if not secret:
        secret = generate_token()
        warn("no token configured; generated a one-time token for this session:")
        typer.secho(f"\n    {secret}\n", bold=True, err=True)
        typer.echo(f"Pass it to the client with --token or {token_env}.", err=True)
    elif len(secret) < MIN_TOKEN_LENGTH:
        raise ConfigurationError(f"token must be at least {MIN_TOKEN_LENGTH} characters long")

    if not is_loopback(ps.host):
        warn(f"listening on {ps.host}: the producer is reachable from the network.")
        if not ps.tls_cert:
            warn("HTTPS is not enabled; source code and the token travel in clear text. "
                 "Only use this on a trusted network, or configure --tls-cert/--tls-key or an SSH tunnel.")

    logging.basicConfig(level=log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    service = ProducerService(
        root,
        max_file_bytes=ps.max_file_bytes,
        max_total_bytes=ps.max_total_bytes,
        cache_ttl_seconds=ps.cache_ttl_seconds,
    )
    app = app_factory(service, secret, max_request_bytes=ps.max_request_bytes)
    scheme = "https" if ps.tls_cert else "http"
    typer.echo(f"{label} serving {root} on {scheme}://{ps.host}:{ps.port}  (Ctrl+C to stop)")
    uvicorn.run(
        app,
        host=ps.host,
        port=ps.port,
        ssl_certfile=str(ps.tls_cert) if ps.tls_cert else None,
        ssl_keyfile=str(ps.tls_key) if ps.tls_key else None,
        log_level=log_level.lower(),
    )
