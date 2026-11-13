import pytest
from fastapi.testclient import TestClient

from conftest import TOKEN, make_service, write
from git_sync.consumer.client import ProducerClient
from git_sync.domain.exceptions import AuthenticationError
from remote_code_assistant.client.connection import ServerClient
from remote_code_assistant.models import ClientMetadata
from remote_code_assistant.server.api import create_app

AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_project_discovery_requires_auth_and_never_exposes_paths(repo):
    with TestClient(create_app(make_service(repo), TOKEN)) as api:
        assert api.get("/api/v1/projects").status_code == 401
        response = api.get("/api/v1/projects", headers=AUTH)
        assert response.json() == {"projects": [repo.name]}
        health = api.get("/health").json()
        assert health["service"] == "remote-code-assistant-server"
        assert health["version"] == "2.0.0"
        assert "repository" not in health


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/v1/status"),
    ("POST", "/api/v1/changes"),
    ("GET", "/api/v1/changes/missing"),
])
def test_unknown_project_metadata_is_rejected(repo, method, path):
    with TestClient(create_app(make_service(repo), TOKEN)) as api:
        response = api.request(method, path, headers=AUTH, params={"project": "../other"})
        assert response.status_code == 404
        assert "unknown project" in response.json()["detail"]


def test_client_project_metadata_is_sent_and_isolated_between_sessions(repo):
    app = create_app(make_service(repo), TOKEN)
    queries = []

    @app.middleware("http")
    async def record_metadata(request, call_next):
        queries.append((request.url.path, dict(request.query_params)))
        return await call_next(request)

    write(repo, "new.txt", "hello")
    first = ClientMetadata(project=repo.name)
    second = ClientMetadata()
    with ServerClient("http://testserver", TOKEN, metadata=first, http_client=TestClient(app)) as client:
        assert client.status().files[0].path == "new.txt"
        snapshot = client.create_change_set()
        assert client.get_change_set(snapshot.change_id) == snapshot
    assert len(queries) == 3
    assert all(params["project"] == repo.name for _, params in queries)
    assert second.project is None


def test_legacy_client_can_still_sync_from_rca_server(repo):
    write(repo, "new.txt", "hello")
    with ProducerClient("http://testserver", TOKEN, http_client=TestClient(create_app(make_service(repo), TOKEN))) as client:
        assert client.status().repository.name == repo.name
        assert client.create_change_set().files[0].path == "new.txt"


def test_rca_authentication_errors_use_new_token_environment_name(repo):
    with ServerClient(
        "http://testserver", "wrong-token", metadata=ClientMetadata(),
        http_client=TestClient(create_app(make_service(repo), TOKEN)),
    ) as client:
        with pytest.raises(AuthenticationError, match="server rejected.*RCA_TOKEN"):
            client.projects()
