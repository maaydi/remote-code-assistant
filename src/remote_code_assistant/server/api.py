"""Authenticated single-project RCA API, compatible with Git sync clients."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.concurrency import run_in_threadpool

from remote_code_assistant import __version__
from remote_code_assistant.domain.exceptions import ConfigurationError, GitCommandError
from remote_code_assistant.models import (
    AgentRequest,
    CommitRequest,
    CommitResponse,
    JobLogs,
    JobResponse,
    JobsResponse,
    ProjectsResponse,
)
from remote_code_assistant.security.authentication import TokenAuthenticator
from remote_code_assistant.server.commit import CommitService
from remote_code_assistant.server.jobs import JobManager
from remote_code_assistant.server.sync_app import create_sync_app
from remote_code_assistant.sync.snapshot_service import SnapshotService


def create_app(
    service: SnapshotService, token: str, *, max_request_bytes: int = 1024 * 1024,
    jobs: JobManager | None = None,
) -> FastAPI:
    name = service.root.name

    def select_project(project: str | None = None) -> None:
        if project is not None and project != name:
            raise HTTPException(status_code=404, detail=f"unknown project: {project}")

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if jobs is not None:
                # Blocks while waiting for running agents; keep it off the event loop.
                await run_in_threadpool(jobs.shutdown)

    app = create_sync_app(
        service, token, max_request_bytes=max_request_bytes,
        project_dependency=select_project,
        service_name="remote-code-assistant-server",
        version=__version__,
        lifespan=lifespan,
    )
    app.title = "Remote Code Assistant Server"

    @app.get("/api/v1/projects", response_model=ProjectsResponse, dependencies=[Depends(TokenAuthenticator(token))])
    def projects() -> ProjectsResponse:
        return ProjectsResponse(projects=[name])

    def manager() -> JobManager:
        if jobs is None:
            raise HTTPException(status_code=503, detail="Copilot execution is disabled on the server")
        return jobs

    auth = [Depends(TokenAuthenticator(token))]

    @app.post("/api/v1/agents/copilot/execute", response_model=JobResponse, status_code=202, dependencies=auth)
    def execute(request: AgentRequest) -> JobResponse:
        try:
            return manager().create(request)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ConfigurationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/jobs", response_model=JobsResponse, dependencies=auth)
    def list_jobs() -> JobsResponse:
        return JobsResponse(jobs=manager().list())

    @app.get("/api/v1/jobs/{job_id}", response_model=JobResponse, dependencies=auth)
    def get_job(job_id: str) -> JobResponse:
        try:
            return manager().get(job_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/jobs/{job_id}/logs", response_model=JobLogs, dependencies=auth)
    def job_logs(job_id: str, offset: int = Query(default=0, ge=0)) -> JobLogs:
        try:
            return manager().logs(job_id, offset)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/jobs/{job_id}/cancel", response_model=JobResponse, dependencies=auth)
    def cancel_job(job_id: str) -> JobResponse:
        try:
            return manager().cancel(job_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    committer = CommitService(service, jobs)

    @app.post("/api/v1/commit", response_model=CommitResponse, dependencies=auth)
    def commit(request: CommitRequest) -> CommitResponse:
        try:
            return committer.commit(request)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ConfigurationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except GitCommandError as exc:
            raise HTTPException(status_code=422, detail=f"git commit failed: {exc.stderr}") from exc

    return app
