"""Server startup: transport and token safety checks, then uvicorn."""

from __future__ import annotations

import logging
from collections.abc import Callable

import typer
import uvicorn
from fastapi import FastAPI

from remote_code_assistant.cli.common import is_loopback, warn
from remote_code_assistant.config import Settings
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.security.authentication import MIN_TOKEN_LENGTH, generate_token
from remote_code_assistant.security.tokens import TokenStore
from remote_code_assistant.server.operations import build_server_operations

LABEL = "Remote Code Assistant server"
TOKEN_ENV = "RCA_TOKEN"


def serve(
    settings: Settings,
    log_level: str = "info",
    *,
    app_factory: Callable[..., FastAPI],
) -> None:
    """Serve every Git repository directly inside ``[server].projects_root``."""
    ss = settings.server
    if ss.projects_root is None:
        raise ConfigurationError(
            "no projects root configured: set [server].projects_root (or --projects-root PATH, "
            "RCA_SERVER_PROJECTS_ROOT) to the folder that contains the repositories to serve"
        )
    projects_root = ss.projects_root.expanduser()
    if not projects_root.is_dir():
        raise ConfigurationError(f"projects root is not a directory: {projects_root}")
    projects_root = projects_root.resolve()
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
    operations = build_server_operations(settings, projects_root, secret)
    if operations.state_dir:
        typer.echo(f"State (jobs, audit log): {operations.state_dir}", err=True)
    app = app_factory(
        projects_root, secret, max_request_bytes=ss.max_request_bytes, tls=bool(ss.tls_cert), ops=operations,
    )
    names = app.state.registry.names(refresh=True)
    scheme = "https" if ss.tls_cert else "http"
    address = f"{scheme}://{ss.host}:{ss.port}"
    found = f"{len(names)} found: {', '.join(names)}" if names else "none found yet; clone repositories into it"
    typer.echo(f"{LABEL} serving projects from {projects_root} ({found}) on {address}  (Ctrl+C to stop)")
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
