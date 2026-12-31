"""Authenticated HTTP client for the Remote Code Assistant server API."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, TypeVar
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ValidationError

from remote_code_assistant.domain.exceptions import (
    AuthenticationError,
    RemoteConcurrentModificationError,
    ServerError,
    ServerNotFoundError,
    ServerUnavailableError,
)
from remote_code_assistant.domain.models import (
    ChangeDiff,
    ChangeSet,
    ChangeSetRequest,
    ChangeSummary,
    DetailedStatus,
    HealthResponse,
)
from remote_code_assistant.git.history import BUNDLE_MEDIA_TYPE, MAX_BUNDLE_BYTES
from remote_code_assistant.models import (
    AgentRequest,
    CapabilitiesResponse,
    ClientMetadata,
    CommitRequest,
    CommitResponse,
    JobLogs,
    JobResponse,
    JobsResponse,
    ProjectInfo,
    ProjectsResponse,
)

M = TypeVar("M", bound=BaseModel)

SERVICE_LABEL = "server"
TOKEN_ENV = "RCA_TOKEN"
# The only routes that are not about one project.
_PROJECT_FREE = ("/health", "/api/v1/projects")
_PROJECT_FREE_PREFIX = "/api/v1/projects/"


@dataclass(frozen=True)
class StreamEvent:
    name: str
    data: dict[str, Any] = field(default_factory=dict)


def parse_events(lines: Iterable[str]) -> Iterator[StreamEvent]:
    """Server-Sent Events from text lines; comments (keepalives) are skipped."""
    name = "message"
    data: list[str] = []
    for line in lines:
        if line == "":
            if data:
                try:
                    payload = json.loads("\n".join(data))
                except ValueError as exc:
                    raise ServerError(f"invalid event from {SERVICE_LABEL}: {exc}") from exc
                if isinstance(payload, dict):
                    yield StreamEvent(name, payload)
            name, data = "message", []
        elif line.startswith(":"):
            continue
        else:
            key, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if key == "event":
                name = value
            elif key == "data":
                data.append(value)


class HttpClient:
    """Talks to ``rca server``. One instance per session; use it as a context manager."""

    def __init__(
        self,
        base_url: str,
        token: str | None,
        *,
        metadata: ClientMetadata | None = None,
        timeout: float = 60.0,
        verify: bool | str = True,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise ServerError(f"{SERVICE_LABEL} URL must start with http:// or https://: {base_url!r}")
        self.base_url = base_url.rstrip("/")
        self.metadata = metadata or ClientMetadata()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if http_client is None:
            self._http = httpx.Client(
                base_url=self.base_url, headers=headers, timeout=timeout, verify=verify
            )
        else:
            self._http = http_client
            self._http.headers.update(headers)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> HttpClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ API
    def health(self) -> HealthResponse:
        return self._request("GET", "/health", HealthResponse)

    def projects(self, *, refresh: bool = False) -> ProjectsResponse:
        """The project names this token may use. ``refresh`` makes the server rescan its projects root now."""
        params = {"refresh": "true"} if refresh else None
        return self._request("GET", "/api/v1/projects", ProjectsResponse, params=params)

    def project(self, name: str) -> ProjectInfo:
        """One project by name; :class:`ServerNotFoundError` saying ``no project with name "NAME"`` otherwise."""
        return self._request("GET", f"/api/v1/projects/{quote(name, safe='')}", ProjectInfo)

    def capabilities(self, *, refresh: bool = False) -> CapabilitiesResponse:
        """What the server can do now. ``refresh`` makes it re-check its agents instead of answering from cache."""
        params = {"refresh": "true"} if refresh else None
        return self._request("GET", "/api/v1/capabilities", CapabilitiesResponse, params=params)

    def status(self, include_untracked: bool = True) -> ChangeSummary:
        params = {"include_untracked": str(include_untracked).lower()}
        return self._request("GET", "/api/v1/status", ChangeSummary, params=params)

    def detailed_status(self, include_untracked: bool = True) -> DetailedStatus | None:
        params = {"include_untracked": str(include_untracked).lower()}
        try:
            return self._request("GET", "/api/v1/status/details", DetailedStatus, params=params)
        except ServerNotFoundError:
            return None

    def create_change_set(self, include_untracked: bool = True) -> ChangeSet:
        body = ChangeSetRequest(include_untracked=include_untracked).model_dump()
        return self._request("POST", "/api/v1/changes", ChangeSet, json=body)

    def get_change_set(self, change_id: str) -> ChangeSet:
        return self._request("GET", f"/api/v1/changes/{change_id}", ChangeSet)

    def change_diff(self, change_id: str, path: str | None = None) -> ChangeDiff:
        """The snapshot's changes against the server's HEAD, optionally limited to one file or directory."""
        params = {"path": path} if path else None
        return self._request("GET", f"/api/v1/changes/{change_id}/diff", ChangeDiff, params=params)

    def start_job(self, agent: str, request: AgentRequest) -> JobResponse:
        # Older servers forbid unknown fields, so omit unused options.
        excluded = {"agent"}  # The path selects the agent; older servers forbid this body field.
        if not request.allow_all:
            excluded.add("allow_all")
        if request.fusion_tier is None:
            excluded.add("fusion_tier")
        return self._request(
            "POST", f"/api/v1/agents/{agent}/execute", JobResponse,
            json=request.model_dump(mode="json", exclude=excluded),
        )

    def jobs(self) -> JobsResponse:
        return self._request("GET", "/api/v1/jobs", JobsResponse)

    def job(self, job_id: str) -> JobResponse:
        return self._request("GET", f"/api/v1/jobs/{job_id}", JobResponse)

    def job_logs(self, job_id: str, offset: int) -> JobLogs:
        return self._request("GET", f"/api/v1/jobs/{job_id}/logs", JobLogs, params={"offset": offset})

    def job_changes(self, job_id: str) -> ChangeSet:
        """The files one job changed, with contents (``GET /api/v1/jobs/{id}/changes``, servers 3.2 and later)."""
        return self._request("GET", f"/api/v1/jobs/{job_id}/changes", ChangeSet)

    def stream_job(self, job_id: str, offset: int = 0) -> Iterator[StreamEvent]:
        """Server-Sent Events of a job's output from ``offset`` (see ``/api/v1/jobs/{id}/stream``).

        Raises :class:`ServerNotFoundError` when the server has no such route (older servers) or job, and
        :class:`ServerUnavailableError` when the connection drops, so the caller can resume or fall back.
        """
        # The server sends a keepalive every few seconds; allow a quiet gap well beyond that.
        base = self._http.timeout
        timeout = httpx.Timeout(
            connect=base.connect, write=base.write, pool=base.pool,
            read=None if base.read is None else max(base.read, 30.0),
        )
        headers = {"Accept": "text/event-stream", "Last-Event-ID": str(offset)}
        with self._transport_errors():
            path = f"/api/v1/jobs/{job_id}/stream"
            with self._http.stream(
                "GET", path, headers=headers, timeout=timeout, params=self._scoped(path, None),
            ) as response:
                if response.status_code >= 400:
                    response.read()
                    self._raise_for_status(response)
                yield from parse_events(response.iter_lines())

    def cancel_job(self, job_id: str) -> JobResponse:
        return self._request("POST", f"/api/v1/jobs/{job_id}/cancel", JobResponse)

    def commit(self, request: CommitRequest) -> CommitResponse:
        # Omit the default so servers older than ``no_verify`` (whose model forbids extra fields) still accept it.
        body = request.model_dump(mode="json", exclude={"no_verify"} if not request.no_verify else None)
        return self._request("POST", "/api/v1/checkpoint", CommitResponse, json=body)

    def commit_bundle(self, count: int) -> bytes:
        path = "/api/v1/commits/bundle"
        data = bytearray()
        with self._transport_errors(), self._http.stream(
            "GET", path, params=self._scoped(path, {"count": count}), headers={"Accept": BUNDLE_MEDIA_TYPE},
        ) as response:
            if response.status_code >= 400:
                response.read()
                self._raise_for_status(response)
            if response.headers.get("Content-Type") != BUNDLE_MEDIA_TYPE:
                raise ServerError(f"expected a Git bundle from {SERVICE_LABEL}")
            for chunk in response.iter_bytes(chunk_size=64 * 1024):
                if len(data) + len(chunk) > MAX_BUNDLE_BYTES:
                    raise ServerError(f"commit bundle exceeds {MAX_BUNDLE_BYTES // (1024 * 1024)} MiB")
                data.extend(chunk)
        return bytes(data)

    # ------------------------------------------------------------- internals
    def _scoped(self, path: str, params: dict[str, Any] | None) -> dict[str, Any] | None:
        """``params`` plus the selected project, for every route that belongs to one project.

        Servers with a single project ignore it on routes that never needed it, so it is always safe to send.
        """
        if self.metadata.project is None or path in _PROJECT_FREE or path.startswith(_PROJECT_FREE_PREFIX):
            return params
        return {**(params or {}), "project": self.metadata.project}

    def _request(self, method: str, path: str, model: type[M], **kwargs: Any) -> M:
        params = self._scoped(path, kwargs.get("params"))
        if params is not None:
            kwargs["params"] = params
        with self._transport_errors():
            response = self._http.request(method, path, **kwargs)

        self._raise_for_status(response)
        try:
            return model.model_validate_json(response.content)
        except ValidationError as exc:
            raise ServerError(f"invalid response from {SERVICE_LABEL} for {path}: {exc}") from exc

    @contextmanager
    def _transport_errors(self) -> Iterator[None]:
        try:
            yield
        except httpx.TimeoutException as exc:
            raise ServerUnavailableError(f"timed out talking to {SERVICE_LABEL} at {self.base_url}") from exc
        except httpx.TransportError as exc:
            raise ServerUnavailableError(
                f"cannot reach {SERVICE_LABEL} at {self.base_url}: {exc.__class__.__name__}: {exc}"
            ) from exc

    def _raise_for_status(self, response: httpx.Response) -> None:
        if response.status_code == 401:
            raise AuthenticationError(
                f"{SERVICE_LABEL} rejected the token (HTTP 401); check --token / {TOKEN_ENV}"
            )
        if response.status_code == 403:
            raise AuthenticationError(f"{SERVICE_LABEL} refused this action: {self._detail(response)}")
        if response.status_code == 429:
            wait = response.headers.get("Retry-After")
            raise ServerError(
                f"{SERVICE_LABEL} is rate limiting this client" + (f"; retry in {wait}s" if wait else "")
            )
        if response.status_code == 409:
            raise RemoteConcurrentModificationError(f"{SERVICE_LABEL}: {self._detail(response)}")
        if response.status_code == 404:
            raise ServerNotFoundError(f"{SERVICE_LABEL} returned HTTP 404: {self._detail(response)}")
        if response.status_code >= 400:
            raise ServerError(f"{SERVICE_LABEL} returned HTTP {response.status_code}: {self._detail(response)}")

    @staticmethod
    def _detail(response: httpx.Response) -> str:
        try:
            return str(response.json().get("detail", response.text))
        except ValueError:
            return response.text[:200]
