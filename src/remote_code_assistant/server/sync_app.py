"""FastAPI application exposing the snapshot REST API (``/health``, ``/api/v1/status``, ``/api/v1/changes``)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from remote_code_assistant import __version__
from remote_code_assistant.domain.exceptions import (
    ChangeSetTooLargeError,
    ConcurrentModificationError,
    GitCommandError,
)
from remote_code_assistant.domain.models import (
    ChangeDiff,
    ChangeSet,
    ChangeSetRequest,
    ChangeSummary,
    DetailedStatus,
    ErrorResponse,
    HealthResponse,
)
from remote_code_assistant.security.ratelimit import RateLimiter
from remote_code_assistant.security.tokens import READ, ScopedAuthenticator, TokenStore
from remote_code_assistant.server.audit import AuditLog, AuditMiddleware
from remote_code_assistant.sync.snapshot_service import SnapshotService

log = logging.getLogger(__name__)


class RequestSizeLimitMiddleware:
    """Rejects request bodies larger than ``max_bytes`` (header and streamed)."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        declared = headers.get(b"content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > self.max_bytes):
            await self._reject(send)
            return

        # Request bodies are small JSON documents: buffer them (bounded) so
        # chunked uploads are limited too, then replay them to the app.
        chunks: list[bytes] = []
        received = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            body = message.get("body", b"")
            received += len(body)
            if received > self.max_bytes:
                await self._reject(send)
                return
            chunks.append(body)
            if not message.get("more_body", False):
                break
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)

    async def _reject(self, send: Send) -> None:
        response = JSONResponse({"detail": "request body too large"}, status_code=413)
        await response({"type": "http"}, _empty_receive, send)


async def _empty_receive() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


_ERRORS = {
    401: {"model": ErrorResponse, "description": "Missing or invalid token"},
    403: {"model": ErrorResponse, "description": "The token lacks the required scope"},
    409: {"model": ErrorResponse, "description": "Working tree changed during snapshot"},
    413: {"model": ErrorResponse, "description": "Request or snapshot too large"},
    429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
}


def create_sync_app(
    service: SnapshotService | None,
    token: str | None,
    *,
    max_request_bytes: int = 1024 * 1024,
    project_dependency: Callable[..., None] | None = None,
    service_name: str = "remote-code-assistant-server",
    version: str = __version__,
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]] | None = None,
    tokens: TokenStore | None = None,
    audit: AuditLog | None = None,
    rate_limit_per_minute: int = 0,
) -> FastAPI:
    """The snapshot API.

    The routes work on the service that ``project_dependency`` stores in ``request.state.service`` (it also
    decides which project a request means). Without one, ``service`` is the only project.
    """
    if project_dependency is None:
        if service is None:
            raise ValueError("either a service or a project dependency is required")
        only = service

        def project_dependency(request: Request) -> None:
            request.state.service = only

    app = FastAPI(
        title="Remote Code Assistant Server",
        version=version,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,  # do not advertise the API surface to unauthenticated clients
    )
    app.add_middleware(RequestSizeLimitMiddleware, max_bytes=max_request_bytes)
    if audit is not None:
        app.add_middleware(AuditMiddleware, audit=audit)  # outermost: sees rejected requests too
    store = tokens if tokens is not None else TokenStore(token)
    limiter = RateLimiter(rate_limit_per_minute) if rate_limit_per_minute > 0 else None
    # Failed logins are counted per client address, so guessing tokens is throttled even without a valid one.
    failures = RateLimiter(max(10, rate_limit_per_minute // 10)) if limiter is not None else None

    def require(scope: str | None, *, project: bool = True) -> list[Any]:
        """The dependencies guarding a route that needs ``scope`` (``None``: any valid token)."""
        dependencies: list[Any] = [Depends(ScopedAuthenticator(store, scope, limiter, failures))]
        if project:
            dependencies.append(Depends(project_dependency))
        return dependencies

    app.state.require = require
    app.state.tokens = store
    protected = require(READ)

    @app.exception_handler(ConcurrentModificationError)
    async def _concurrent(_: Request, exc: ConcurrentModificationError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(ChangeSetTooLargeError)
    async def _too_large(_: Request, exc: ChangeSetTooLargeError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=413)

    @app.exception_handler(GitCommandError)
    async def _git_failed(_: Request, exc: GitCommandError) -> JSONResponse:
        log.error("git command failed: %s", exc)
        return JSONResponse({"detail": "git inspection failed on the server"}, status_code=500)

    @app.get("/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        return HealthResponse(version=version, service=service_name)

    # Endpoints are sync functions: FastAPI runs them in a worker thread, so
    # blocking Git subprocess calls never stall the event loop.
    def project_service(request: Request) -> SnapshotService:
        found: SnapshotService = request.state.service
        return found

    @app.get("/api/v1/status", response_model=ChangeSummary, dependencies=protected, responses=_ERRORS)
    def get_status(http: Request, include_untracked: bool = True) -> ChangeSummary:
        return project_service(http).status(include_untracked)

    @app.get("/api/v1/status/details", response_model=DetailedStatus, dependencies=protected, responses=_ERRORS)
    def get_detailed_status(http: Request, include_untracked: bool = True) -> DetailedStatus:
        return project_service(http).detailed_status(include_untracked)

    @app.post("/api/v1/changes", response_model=ChangeSet, dependencies=protected, responses=_ERRORS)
    def create_changes(http: Request, request: ChangeSetRequest | None = Body(default=None)) -> ChangeSet:
        change_set = project_service(http).create_change_set(request or ChangeSetRequest())
        log.info("served snapshot %s (%d files)", change_set.change_id, len(change_set.files))
        return change_set

    @app.get(
        "/api/v1/changes/{change_id}", response_model=ChangeSet, dependencies=protected, responses=_ERRORS
    )
    def get_changes(http: Request, change_id: str) -> ChangeSet:
        change_set = project_service(http).get_change_set(change_id)
        if change_set is None:
            raise HTTPException(status_code=404, detail="snapshot not found or expired")
        return change_set

    @app.get(
        "/api/v1/changes/{change_id}/diff", response_model=ChangeDiff, dependencies=protected, responses=_ERRORS
    )
    def get_change_diff(http: Request, change_id: str, path: str | None = None) -> ChangeDiff:
        diff = project_service(http).change_diff(change_id, path)
        if diff is None:
            raise HTTPException(status_code=404, detail="snapshot not found or expired")
        return diff

    return app
