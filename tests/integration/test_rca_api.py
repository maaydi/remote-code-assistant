import pytest
from conftest import TOKEN, git, make_service, write
from fastapi.testclient import TestClient

from git_sync.consumer.client import ProducerClient
from git_sync.domain.exceptions import AuthenticationError
from remote_code_assistant import __version__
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
        assert health["version"] == __version__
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


def _commit_body(api, repo, **extra):
    summary = api.get("/api/v1/status", headers=AUTH).json()
    return {
        "project": repo.name, "message": "Remote work", "head": summary["repository"]["head"],
        "files": summary["files"], **extra,
    }


def test_commit_rejects_changes_that_differ_from_the_fetched_snapshot(repo):
    write(repo, "a.txt", "fetched")
    with TestClient(create_app(make_service(repo), TOKEN)) as api:
        body = _commit_body(api, repo)
        write(repo, "a.txt", "changed after fetch")
        response = api.post("/api/v1/commit", headers=AUTH, json=body)
        assert response.status_code == 409
        assert "run /fetch again" in response.json()["detail"]
        assert git(repo, "status", "--porcelain") == "?? a.txt\n"


def test_commit_uses_requested_author_identity(repo):
    git(repo, "config", "--unset", "user.name")
    git(repo, "config", "--unset", "user.email")
    write(repo, "a.txt", "fetched")
    with TestClient(create_app(make_service(repo), TOKEN)) as api:
        invalid = api.post("/api/v1/commit", headers=AUTH, json=_commit_body(api, repo, author="no email"))
        assert invalid.status_code == 400
        response = api.post(
            "/api/v1/commit", headers=AUTH, json=_commit_body(api, repo, author="Remote Bot <bot@example.com>"),
        )
        assert response.status_code == 200, response.text
        assert response.json()["files"] == 1
        assert git(repo, "log", "-1", "--format=%an <%ae>|%cn <%ce>") == (
            "Remote Bot <bot@example.com>|Remote Bot <bot@example.com>\n"
        )


def test_commit_is_rejected_while_copilot_job_is_running(repo):
    from remote_code_assistant.config import CopilotSettings
    from remote_code_assistant.models import AgentRequest, JobResponse
    from remote_code_assistant.server.jobs import JobManager, _Job

    write(repo, "a.txt", "fetched")
    service = make_service(repo)
    jobs = JobManager(service, None, CopilotSettings(enabled=True), None)
    request = AgentRequest(project=repo.name, prompt="task", idempotency_key="key")
    jobs.jobs["running"] = _Job(request, JobResponse(id="running", project=repo.name, status="running"))
    with TestClient(create_app(service, TOKEN, jobs=jobs)) as api:
        response = api.post("/api/v1/commit", headers=AUTH, json=_commit_body(api, repo))
        assert response.status_code == 409
        assert "Copilot job is running" in response.json()["detail"]
        jobs.jobs["running"].response.status = "completed"
        assert api.post("/api/v1/commit", headers=AUTH, json=_commit_body(api, repo)).status_code == 200


def test_job_manager_is_shut_down_when_the_server_stops(repo):
    class RecordingJobs:
        def __init__(self):
            self.shutdowns = 0

        def shutdown(self):
            self.shutdowns += 1

    jobs = RecordingJobs()
    with TestClient(create_app(make_service(repo), TOKEN, jobs=jobs)) as api:
        assert api.get("/health").status_code == 200
        assert jobs.shutdowns == 0
    assert jobs.shutdowns == 1
