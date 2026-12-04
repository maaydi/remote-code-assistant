"""Server startup: transport and token safety checks, then uvicorn."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

import typer
import uvicorn
from fastapi import FastAPI

from remote_code_assistant.cli.common import is_loopback, warn
from remote_code_assistant.config import Settings
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.security.authentication import MIN_TOKEN_LENGTH, generate_token
from remote_code_assistant.security.tokens import TokenStore
from remote_code_assistant.server.operations import build_operations
from remote_code_assistant.sync.snapshot_service import SnapshotService

LABEL = "Remote Code Assistant server"
TOKEN_ENV = "RCA_TOKEN"


def serve(
    settings: Settings,
    log_level: str = "info",
    *,
    app_factory: Callable[..., FastAPI],
) -> None:
    """Start the server for ``settings.server.project`` (default: the current directory)."""
    ss = settings.server
    root = gitcmd.repo_root(ss.project or Path.cwd())
    if bool(ss.tls_cert) != bool(ss.tls_key):
        raise ConfigurationError("--tls-cert and --tls-key must be provided together")

    secret = settings.token
    tokens_file = settings.security.tokens_file
    file_tokens = TokenStore(None, tokens_file.expanduser()) if tokens_file else None
    if not secret and not (file_tokens and len(file_tokens)):
        secret = generate_token()
        warn("no token configured; generated a one-time token for this session:")
        typer.secho(f"\n    {secret}\n", bold=True, err=True)
        typer.echo(f"Pass it to the client with --token or {TOKEN_ENV}.", err=True)
    elif secret and len(secret) < MIN_TOKEN_LENGTH:
        raise ConfigurationError(f"token must be at least {MIN_TOKEN_LENGTH} characters long")

    if not is_loopback(ss.host):
        warn(f"listening on {ss.host}: the server is reachable from the network.")
        if not ss.tls_cert:
            warn("HTTPS is not enabled; source code and the token travel in clear text. "
                 "Only use this on a trusted network, or configure --tls-cert/--tls-key or an SSH tunnel.")

    logging.basicConfig(level=log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    operations = build_operations(settings, root, secret)
    if operations.state_dir:
        typer.echo(f"State (jobs, audit log): {operations.state_dir}", err=True)
    service = SnapshotService(
        root,
        max_file_bytes=ss.max_file_bytes,
        max_total_bytes=ss.max_total_bytes,
        cache_ttl_seconds=ss.cache_ttl_seconds,
    )
    app = app_factory(service, secret, max_request_bytes=ss.max_request_bytes, tls=bool(ss.tls_cert), ops=operations)
    scheme = "https" if ss.tls_cert else "http"
    typer.echo(f"{LABEL} serving {root} on {scheme}://{ss.host}:{ss.port}  (Ctrl+C to stop)")
    uvicorn.run(
        app,
        host=ss.host,
        port=ss.port,
        ssl_certfile=str(ss.tls_cert) if ss.tls_cert else None,
        ssl_keyfile=str(ss.tls_key) if ss.tls_key else None,
        log_level=log_level.lower(),
        # Live job streams (SSE) stay open; do not let one hold up Ctrl+C until its job ends.
        timeout_graceful_shutdown=5,
    )
