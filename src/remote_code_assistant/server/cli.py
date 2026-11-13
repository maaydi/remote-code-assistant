"""Server command and configuration adapter."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from git_sync.cli.common import handle_errors
from git_sync.cli.producer import serve
from remote_code_assistant.config import load_settings
from remote_code_assistant.server.api import create_app


@handle_errors
def server(
    ctx: typer.Context,
    project: Annotated[Path | None, typer.Option("--project", "-p", help="Repository to expose.")] = None,
    host: Annotated[str | None, typer.Option(help="Bind address (default: 127.0.0.1).")] = None,
    port: Annotated[int | None, typer.Option(help="TCP port (default: 8765).")] = None,
    token: Annotated[str | None, typer.Option(help="Shared token; prefer RCA_TOKEN.")] = None,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    tls_cert: Annotated[Path | None, typer.Option(help="HTTPS certificate (PEM).")] = None,
    tls_key: Annotated[Path | None, typer.Option(help="HTTPS private key (PEM).")] = None,
    max_request_bytes: Annotated[int | None, typer.Option()] = None,
    max_file_bytes: Annotated[int | None, typer.Option()] = None,
    max_total_bytes: Annotated[int | None, typer.Option()] = None,
    log_level: Annotated[str, typer.Option()] = "info",
) -> None:
    """Serve one Git project on the remote machine."""
    parent = ctx.obj or {}
    inherited_token = parent.get("overrides", {}).get("security", {}).get("token")
    settings = load_settings(config or parent.get("config"), {
        "server": {
            "project": project, "host": host, "port": port, "tls_cert": tls_cert, "tls_key": tls_key,
            "max_request_bytes": max_request_bytes, "max_file_bytes": max_file_bytes,
            "max_total_bytes": max_total_bytes,
        },
        "security": {"token": token if token is not None else inherited_token},
    })
    serve(
        settings.sync_settings(), log_level, app_factory=create_app,
        label="Remote Code Assistant server", token_env="RCA_TOKEN",
    )
