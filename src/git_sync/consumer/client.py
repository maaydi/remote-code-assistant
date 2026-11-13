"""HTTP client used by the consumer to talk to a producer."""

from __future__ import annotations

from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from git_sync.domain.exceptions import (
    AuthenticationError,
    ProducerError,
    ProducerUnavailableError,
    RemoteConcurrentModificationError,
)
from git_sync.domain.models import ChangeSet, ChangeSetRequest, ChangeSummary, HealthResponse

M = TypeVar("M", bound=BaseModel)


class ProducerClient:
    service_label = "producer"
    token_env = "GIT_SYNC_TOKEN"

    def __init__(
        self,
        base_url: str,
        token: str | None,
        *,
        timeout: float = 60.0,
        verify: bool | str = True,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise ProducerError(f"{self.service_label} URL must start with http:// or https://: {base_url!r}")
        self.base_url = base_url.rstrip("/")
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

    def __enter__(self) -> ProducerClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ API
    def health(self) -> HealthResponse:
        return self._request("GET", "/health", HealthResponse)

    def status(self, include_untracked: bool = True) -> ChangeSummary:
        params = {"include_untracked": str(include_untracked).lower()}
        return self._request("GET", "/api/v1/status", ChangeSummary, params=params)

    def create_change_set(self, include_untracked: bool = True) -> ChangeSet:
        body = ChangeSetRequest(include_untracked=include_untracked).model_dump()
        return self._request("POST", "/api/v1/changes", ChangeSet, json=body)

    def get_change_set(self, change_id: str) -> ChangeSet:
        return self._request("GET", f"/api/v1/changes/{change_id}", ChangeSet)

    # ------------------------------------------------------------- internals
    def _request(self, method: str, path: str, model: type[M], **kwargs: Any) -> M:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.TimeoutException as exc:
            raise ProducerUnavailableError(f"timed out talking to {self.service_label} at {self.base_url}") from exc
        except httpx.TransportError as exc:
            raise ProducerUnavailableError(
                f"cannot reach {self.service_label} at {self.base_url}: {exc.__class__.__name__}: {exc}"
            ) from exc

        if response.status_code == 401:
            raise AuthenticationError(
                f"{self.service_label} rejected the token (HTTP 401); check --token / {self.token_env}"
            )
        if response.status_code == 409:
            raise RemoteConcurrentModificationError(f"{self.service_label}: {self._detail(response)}")
        if response.status_code >= 400:
            raise ProducerError(f"{self.service_label} returned HTTP {response.status_code}: {self._detail(response)}")
        try:
            return model.model_validate_json(response.content)
        except ValidationError as exc:
            raise ProducerError(f"invalid response from {self.service_label} for {path}: {exc}") from exc

    @staticmethod
    def _detail(response: httpx.Response) -> str:
        try:
            return str(response.json().get("detail", response.text))
        except ValueError:
            return response.text[:200]
