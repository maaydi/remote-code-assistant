"""Server command and configuration adapter."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from remote_code_assistant.cli.common import handle_errors
from remote_code_assistant.config import load_settings
from remote_code_assistant.server.api import create_app
from remote_code_assistant.server.factory import RuntimeFactory
from remote_code_assistant.server.projects import FolderProjects
from remote_code_assistant.server.startup import serve


@handle_errors
def server(
    ctx: typer.Context,
    projects_root: Annotated[
        Path | None,
        typer.Option("--projects-root", help="Folder whose Git repositories are served, one project per folder."),
    ] = None,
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
    state_dir: Annotated[Path | None, typer.Option("--state-dir", help="Where jobs and the audit log are kept.")] = None,
    tokens_file: Annotated[Path | None, typer.Option("--tokens-file", help="Named, scoped tokens (see rca token).")] = None,
) -> None:
    """Serve every Git repository in the projects root on the remote machine."""
    parent = ctx.obj or {}
    inherited_token = parent.get("overrides", {}).get("security", {}).get("token")
    settings = load_settings(config or parent.get("config"), {
        "server": {
            "projects_root": projects_root, "host": host, "port": port, "tls_cert": tls_cert, "tls_key": tls_key,
            "max_request_bytes": max_request_bytes, "max_file_bytes": max_file_bytes,
            "max_total_bytes": max_total_bytes, "state_dir": state_dir,
        },
        "security": {"token": token if token is not None else inherited_token, "tokens_file": tokens_file},
    })

    def app_factory(projects_root, secret, *, max_request_bytes, tls, ops):
        """The API over every project found in ``projects_root``; each one is built when first used."""
        catalog = FolderProjects(
            projects_root, RuntimeFactory(settings, secret, ops, projects_root), exclude=settings.server.exclude,
        )
        return create_app(
            catalog, secret, max_request_bytes=max_request_bytes, tls=tls,
            tokens=ops.tokens, audit=ops.audit, rate_limit_per_minute=ops.rate_limit_per_minute,
            agents=settings.agents,
        )

    serve(settings, log_level, app_factory=app_factory)
