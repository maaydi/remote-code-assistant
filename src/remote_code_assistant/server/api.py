"""Authenticated RCA API over the projects of one server, compatible with Git sync clients."""

from __future__ import annotations

import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from logging import getLogger

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response, StreamingResponse

from remote_code_assistant import __version__
from remote_code_assistant.config import AgentConfig, Settings
from remote_code_assistant.domain.exceptions import ConfigurationError, GitCommandError
from remote_code_assistant.domain.models import ChangeSet
from remote_code_assistant.git.history import BUNDLE_MEDIA_TYPE, MAX_IMPORT_COMMITS, BundleTooLargeError, export_bundle
from remote_code_assistant.models import (
    AgentRequest,
    CapabilitiesResponse,
    CommitRequest,
    CommitResponse,
    JobLogs,
    JobResponse,
    JobsResponse,
    ProjectInfo,
    ProjectsResponse,
)
from remote_code_assistant.security.tokens import CHECKPOINT, READ, RUN, TokenStore
from remote_code_assistant.server.audit import AuditLog
from remote_code_assistant.server.capabilities import COPILOT, CapabilityService
from remote_code_assistant.server.commit import CommitService
from remote_code_assistant.server.jobs import JobManager
from remote_code_assistant.server.projects import (
    InvalidProjectNameError,
    ProjectAccessError,
    ProjectCatalog,
    ProjectRegistry,
    ProjectRequiredError,
    ProjectRuntime,
    UnknownProjectError,
)
from remote_code_assistant.server.stream import job_events
from remote_code_assistant.server.sync_app import create_sync_app
from remote_code_assistant.sync.snapshot_service import SnapshotService

log = getLogger(__name__)


def create_app(
    projects: SnapshotService | ProjectCatalog,
    token: str | None,
    *,
    max_request_bytes: int = 1024 * 1024,
    jobs: JobManager | None = None,
    agent_config: AgentConfig | None = None,
    tls: bool = False,
    tokens: TokenStore | None = None,
    audit: AuditLog | None = None,
    rate_limit_per_minute: int = 0,
    agents: list[AgentConfig] | None = None,
    settings: Settings | None = None,
) -> FastAPI:
    """``projects`` is a catalog (``rca server``: the projects found in its projects root), or a single service
    (then ``jobs`` and ``agent_config`` describe it)."""
    configured_agents = tuple((settings.agents if settings is not None else []) if agents is None else agents)
    registry: ProjectCatalog
    if isinstance(projects, ProjectCatalog):
        registry = projects
        if configured_agents and isinstance(registry, ProjectRegistry):
            for runtime in registry:
                if not runtime.agent_configs:
                    runtime.agent_configs = configured_agents
    else:
        default_config = (
            AgentConfig(name="copilot", enabled=False)
            if not getattr(jobs, "settings", None)
            else (jobs.settings if jobs is not None and hasattr(jobs, "settings") else None)
        )
        registry = ProjectRegistry(
            [
                ProjectRuntime(
                    projects.root.name,
                    projects,
                    jobs,
                    agent_config or default_config or AgentConfig(name="copilot", enabled=False),
                    configured_agents,
                )
            ]
        )
    started_at = datetime.now(UTC)
    # Per project, made on first use (projects come and go while the server runs). Keyed by name, and remade
    # when the name now stands for another runtime (a folder that was removed and cloned again).
    services_lock = threading.Lock()
    capability_services: dict[str, tuple[ProjectRuntime, CapabilityService]] = {}
    commit_services: dict[str, tuple[ProjectRuntime, CommitService]] = {}

    def capabilities_of(runtime: ProjectRuntime) -> CapabilityService:
        with services_lock:
            cached = capability_services.get(runtime.name)
            if cached is None or cached[0] is not runtime:
                cached = runtime, CapabilityService(
                    root=runtime.root,
                    name=runtime.name,
                    version=__version__,
                    started_at=started_at,
                    tls=tls,
                    jobs=runtime.jobs,
                    agent_config=runtime.settings,
                    agents=runtime.agent_configs,
                    default_agent=settings.execution.default_agent if settings is not None else runtime.default_agent,
                )
                capability_services[runtime.name] = cached
            return cached[1]

    def committer_of(runtime: ProjectRuntime) -> CommitService:
        with services_lock:
            cached = commit_services.get(runtime.name)
            if cached is None or cached[0] is not runtime:
                cached = runtime, CommitService(runtime.service, runtime.jobs, runtime.name)
                commit_services[runtime.name] = cached
            return cached[1]

    def allowed_projects(request: Request) -> frozenset[str] | None:
        principal = getattr(request.state, "principal", None)
        return principal.projects if principal is not None else None

    def find(request: Request, name: str | None) -> ProjectRuntime:
        """The project ``name`` means to this token, as an HTTP error when there is none.

        A project the token may not use gets the same 404 as one that does not exist, so a limited token
        cannot learn which other projects the server has.
        """
        try:
            return registry.resolve(name, allowed_projects(request))
        except (ProjectRequiredError, InvalidProjectNameError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except UnknownProjectError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ProjectAccessError as exc:
            raise HTTPException(status_code=404, detail=str(UnknownProjectError(exc.name))) from exc

    def lookup(request: Request, name: str | None) -> ProjectRuntime:
        """The project a request means, if the token may use it; remembers it for the route and the audit log."""
        runtime = find(request, name)
        request.state.runtime = runtime
        request.state.service = runtime.service
        request.state.project = runtime.name
        return runtime

    def select_project(request: Request, project: str | None = Query(default=None)) -> None:
        lookup(request, project)

    def current(request: Request) -> ProjectRuntime:
        found: ProjectRuntime = request.state.runtime
        return found

    def enabled_agents(runtime: ProjectRuntime) -> list[str]:
        """Names from configuration only; this intentionally never probes a CLI."""
        if runtime.agent_configs:
            return [agent.name for agent in runtime.agent_configs if agent.enabled]
        if runtime.jobs is not None and runtime.settings.enabled:
            return [COPILOT]
        if runtime.settings.enabled:
            return [COPILOT]
        return []

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            # Blocks while waiting for running agents; keep it off the event loop.
            await run_in_threadpool(registry.shutdown)

    app = create_sync_app(
        None,
        token,
        max_request_bytes=max_request_bytes,
        project_dependency=select_project,
        service_name="remote-code-assistant-server",
        version=__version__,
        lifespan=lifespan,
        tokens=tokens,
        audit=audit,
        rate_limit_per_minute=rate_limit_per_minute,
    )
    app.title = "Remote Code Assistant Server"
    app.state.registry = registry
    require = app.state.require

    # Not tied to one project: lists the ones this token may use (names only, never paths). ``refresh`` rescans
    # the projects root instead of answering from the last scan (a few seconds old at most).
    @app.get("/api/v1/projects", response_model=ProjectsResponse, dependencies=require(READ, project=False))
    def list_projects(http: Request, refresh: bool = False) -> ProjectsResponse:
        return ProjectsResponse(projects=registry.names(allowed_projects(http), refresh=refresh))

    # One project by name: what ``/use NAME`` asks before switching. 404 "no project with name ..." otherwise.
    @app.get("/api/v1/projects/{name}", response_model=ProjectInfo, dependencies=require(READ, project=False))
    def get_project(http: Request, name: str) -> ProjectInfo:
        runtime = find(http, name)
        names = enabled_agents(runtime)
        return ProjectInfo(name=runtime.name, agents=names, execution_enabled=runtime.jobs is not None and bool(names))

    def manager(runtime: ProjectRuntime) -> JobManager:
        if runtime.jobs is None:
            raise HTTPException(status_code=503, detail="Agent execution is disabled on the server")
        return runtime.jobs

    # Routes that carry the project in their body choose it themselves; every other route names it in the
    # ``project`` query parameter, which may be left out only when the server has a single project.
    read = require(READ)
    run_in_body = require(RUN, project=False)
    run_in_query = require(RUN)
    checkpoints = require(CHECKPOINT, project=False)

    @app.get("/api/v1/commits/bundle", response_class=Response, dependencies=read)
    def commit_bundle(http: Request, count: int = Query(ge=1, le=MAX_IMPORT_COMMITS)) -> Response:
        try:
            bundle = export_bundle(current(http).root, count)
        except ConfigurationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except BundleTooLargeError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except (GitCommandError, OSError) as exc:
            log.exception("could not export commits for project %s", current(http).name)
            raise HTTPException(status_code=500, detail="could not export Git commits") from exc
        return Response(bundle, media_type=BUNDLE_MEDIA_TYPE, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/agents/available", response_model=list[str], dependencies=read)
    def list_available_agents(http: Request) -> list[str]:
        """List enabled agent names without running any agent CLI process."""
        return enabled_agents(current(http))

    @app.get("/api/v1/capabilities", response_model=CapabilitiesResponse, dependencies=read)
    def get_capabilities(request: Request, refresh: bool = False) -> CapabilitiesResponse:
        response = capabilities_of(current(request)).capabilities(refresh=refresh)
        actor = getattr(request.state, "actor", None)
        scopes = app.state.tokens.scopes_of(actor) if actor else []
        limited_to = app.state.tokens.projects_of(actor) if actor else []
        return response.model_copy(update={"token_name": actor, "scopes": scopes, "token_projects": limited_to})

    # One route for every agent (``/agents/copilot/execute`` is simply the copilot case). Choosing the
    # agent is the only thing the route knows about providers; everything else is the job manager's.
    @app.post("/api/v1/agents/{agent}/execute", response_model=JobResponse, status_code=202, dependencies=run_in_body)
    def execute(agent: str, http: Request, body: AgentRequest) -> JobResponse:
        runtime = lookup(http, body.project)
        if runtime.agent_configs:
            if agent not in enabled_agents(runtime):
                raise HTTPException(status_code=409, detail=f"agent is not enabled: {agent}")
        elif agent == COPILOT:
            if runtime.jobs is None or not runtime.settings.enabled:
                raise HTTPException(status_code=503, detail="Copilot execution is disabled on the server")
        else:
            raise HTTPException(status_code=404, detail=f"unknown agent: {agent}")
        if "agent" in body.model_fields_set and body.agent != agent:
            raise HTTPException(status_code=400, detail="body agent must match the agent in the URL")
        body = body.model_copy(update={"agent": agent})
        try:
            return manager(runtime).create(body)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ConfigurationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/jobs", response_model=JobsResponse, dependencies=read)
    def list_jobs(http: Request) -> JobsResponse:
        return JobsResponse(jobs=manager(current(http)).list())

    @app.get("/api/v1/jobs/{job_id}", response_model=JobResponse, dependencies=read)
    def get_job(http: Request, job_id: str) -> JobResponse:
        try:
            return manager(current(http)).get(job_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/jobs/{job_id}/logs", response_model=JobLogs, dependencies=read)
    def job_logs(http: Request, job_id: str, offset: int = Query(default=0, ge=0)) -> JobLogs:
        try:
            return manager(current(http)).logs(job_id, offset)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/jobs/{job_id}/changes", response_model=ChangeSet, dependencies=read)
    def job_changes(http: Request, job_id: str) -> ChangeSet:
        try:
            return manager(current(http)).changes(job_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/v1/jobs/{job_id}/stream", dependencies=read)
    def stream_job(
        http: Request,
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
        read_logs = manager(current(http)).logs
        try:
            read_logs(job_id, start)  # unknown job or bad offset must be an HTTP error, not a broken stream
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return StreamingResponse(
            job_events(lambda position: read_logs(job_id, position), start),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/v1/jobs/{job_id}/cancel", response_model=JobResponse, dependencies=run_in_query)
    def cancel_job(http: Request, job_id: str) -> JobResponse:
        try:
            return manager(current(http)).cancel(job_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    def run_commit(http: Request, body: CommitRequest) -> CommitResponse:
        runtime = lookup(http, body.project)
        try:
            return committer_of(runtime).commit(body)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ConfigurationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except GitCommandError as exc:
            raise HTTPException(status_code=422, detail=f"git commit failed: {exc.stderr}") from exc

    @app.post("/api/v1/checkpoint", response_model=CommitResponse, dependencies=checkpoints)
    def checkpoint(http: Request, body: CommitRequest) -> CommitResponse:
        return run_commit(http, body)

    return app
