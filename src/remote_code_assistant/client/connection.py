"""RCA transport reusing the existing authenticated Git sync HTTP client."""

from __future__ import annotations

from typing import Any

import httpx

from git_sync.consumer.client import M, ProducerClient
from remote_code_assistant.models import ClientMetadata, ProjectsResponse


class ServerClient(ProducerClient):
    service_label = "server"
    token_env = "RCA_TOKEN"

    def __init__(
        self,
        base_url: str,
        token: str | None,
        *,
        metadata: ClientMetadata,
        timeout: float = 60.0,
        verify: bool | str = True,
        http_client: httpx.Client | None = None,
    ) -> None:
        super().__init__(base_url, token, timeout=timeout, verify=verify, http_client=http_client)
        self.metadata = metadata

    def projects(self) -> ProjectsResponse:
        return self._request("GET", "/api/v1/projects", ProjectsResponse)

    def _request(self, method: str, path: str, model: type[M], **kwargs: Any) -> M:
        if self.metadata.project is not None and path.startswith(("/api/v1/status", "/api/v1/changes")):
            kwargs["params"] = {**kwargs.get("params", {}), "project": self.metadata.project}
        return super()._request(method, path, model, **kwargs)
