"""Authenticated single-project RCA API, compatible with Git sync clients."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse

from remote_code_assistant import __version__
from remote_code_assistant.config import CopilotSettings
from remote_code_assistant.domain.exceptions import ConfigurationError, GitCommandError
from remote_code_assistant.domain.models import ChangeSet
from remote_code_assistant.models import (
    AgentRequest,
    CapabilitiesResponse,
    CommitRequest,
    CommitResponse,
    JobLogs,
    JobResponse,
    JobsResponse,
    ProjectsResponse,
)
from remote_code_assistant.security.tokens import CHECKPOINT, READ, RUN, TokenStore
from remote_code_assistant.server.audit import AuditLog
from remote_code_assistant.server.capabilities import COPILOT, CapabilityService
from remote_code_assistant.server.commit import CommitService
from remote_code_assistant.server.jobs import JobManager
from remote_code_assistant.server.stream import job_events
from remote_code_assistant.server.sync_app import create_sync_app
from remote_code_assistant.sync.snapshot_service import SnapshotService

# Sent with the pre-3.0 route names; they keep working for all of 3.x and are removed in 4.0.
_COMMIT_DEPRECATION = {"Deprecation": "true", "Link": '</api/v1/checkpoint>; rel="successor-version"'}


def create_app(
    service: SnapshotService, token: str | None, *, max_request_bytes: int = 1024 * 1024,
    jobs: JobManager | None = None, copilot: CopilotSettings | None = None, tls: bool = False,
    tokens: TokenStore | None = None, audit: AuditLog | None = None, rate_limit_per_minute: int = 0,
) -> FastAPI:
    name = service.root.name
    capabilities = CapabilityService(
        root=service.root, version=__version__, started_at=datetime.now(UTC), tls=tls, jobs=jobs,
        settings=getattr(jobs, "settings", None) or copilot or CopilotSettings(),
    )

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
        tokens=tokens, audit=audit, rate_limit_per_minute=rate_limit_per_minute,
    )
    app.title = "Remote Code Assistant Server"
    require = app.state.require

    @app.get("/api/v1/projects", response_model=ProjectsResponse, dependencies=require(READ, project=False))
    def projects() -> ProjectsResponse:
        return ProjectsResponse(projects=[name])

    def manager() -> JobManager:
        if jobs is None:
            raise HTTPException(status_code=503, detail="Copilot execution is disabled on the server")
        return jobs

    read = require(READ, project=False)
    run = require(RUN, project=False)
    checkpoints = require(CHECKPOINT, project=False)

    @app.get("/api/v1/capabilities", response_model=CapabilitiesResponse, dependencies=read)
    def get_capabilities(
        request: Request, refresh: bool = False,
    ) -> CapabilitiesResponse:
        response = capabilities.capabilities(refresh=refresh)
        actor = getattr(request.state, "actor", None)
        scopes = app.state.tokens.scopes_of(actor) if actor else []
        return response.model_copy(update={"token_name": actor, "scopes": scopes})

    # One route for every agent (``/agents/copilot/execute`` is simply the copilot case). Choosing the
    # agent is the only thing the route knows about providers; everything else is the job manager's.
    @app.post("/api/v1/agents/{agent}/execute", response_model=JobResponse, status_code=202, dependencies=run)
    def execute(agent: str, request: AgentRequest) -> JobResponse:
        if agent != COPILOT:
            raise HTTPException(status_code=404, detail=f"unknown agent: {agent}")
        try:
            return manager().create(request)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ConfigurationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/jobs", response_model=JobsResponse, dependencies=read)
    def list_jobs() -> JobsResponse:
        return JobsResponse(jobs=manager().list())

    @app.get("/api/v1/jobs/{job_id}", response_model=JobResponse, dependencies=read)
    def get_job(job_id: str) -> JobResponse:
        try:
            return manager().get(job_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/jobs/{job_id}/logs", response_model=JobLogs, dependencies=read)
    def job_logs(job_id: str, offset: int = Query(default=0, ge=0)) -> JobLogs:
        try:
            return manager().logs(job_id, offset)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/jobs/{job_id}/changes", response_model=ChangeSet, dependencies=read)
    def job_changes(job_id: str) -> ChangeSet:
        try:
            return manager().changes(job_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/v1/jobs/{job_id}/stream", dependencies=read)
    def stream_job(
        job_id: str,
        offset: int | None = Query(default=None, ge=0),
        last_event_id: str | None = Header(default=None),
    ) -> StreamingResponse:
        # Resume point: the browser-style Last-Event-ID header wins over the query parameter.
        if last_event_id is not None:
            if not last_event_id.isdigit():
                raise HTTPException(status_code=400, detail="invalid Last-Event-ID")
            start = int(last_event_id)
        else:
            start = offset or 0
        read = manager().logs
        try:
            read(job_id, start)  # unknown job or bad offset must be an HTTP error, not a broken stream
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return StreamingResponse(
            job_events(lambda position: read(job_id, position), start),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/v1/jobs/{job_id}/cancel", response_model=JobResponse, dependencies=run)
    def cancel_job(job_id: str) -> JobResponse:
        try:
            return manager().cancel(job_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    committer = CommitService(service, jobs)

    def run_commit(request: CommitRequest) -> CommitResponse:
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

    @app.post("/api/v1/checkpoint", response_model=CommitResponse, dependencies=checkpoints)
    def checkpoint(request: CommitRequest) -> CommitResponse:
        return run_commit(request)

    @app.post("/api/v1/commit", response_model=CommitResponse, dependencies=checkpoints, deprecated=True)
    def commit(request: CommitRequest, response: Response) -> CommitResponse:
        try:
            result = run_commit(request)
        except HTTPException as exc:
            raise HTTPException(exc.status_code, exc.detail, headers=_COMMIT_DEPRECATION) from exc
        response.headers.update(_COMMIT_DEPRECATION)
        return result

    return app
