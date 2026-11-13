"""Authenticated single-project RCA API, compatible with Git sync clients."""

from __future__ import annotations

from fastapi import Depends, FastAPI, HTTPException

from git_sync.producer.server import create_app as create_sync_app
from git_sync.producer.service import ProducerService
from git_sync.security.authentication import TokenAuthenticator
from remote_code_assistant import __version__
from remote_code_assistant.models import ProjectsResponse


def create_app(service: ProducerService, token: str, *, max_request_bytes: int = 1024 * 1024) -> FastAPI:
    name = service.root.name

    def select_project(project: str | None = None) -> None:
        if project is not None and project != name:
            raise HTTPException(status_code=404, detail=f"unknown project: {project}")

    app = create_sync_app(
        service, token, max_request_bytes=max_request_bytes,
        project_dependency=select_project,
        service_name="remote-code-assistant-server",
        version=__version__,
    )
    app.title = "Remote Code Assistant Server"

    @app.get("/api/v1/projects", response_model=ProjectsResponse, dependencies=[Depends(TokenAuthenticator(token))])
    def projects() -> ProjectsResponse:
        return ProjectsResponse(projects=[name])

    return app
