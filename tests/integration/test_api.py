import pytest
from conftest import TOKEN, git, make_service, write
from fastapi.testclient import TestClient

from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.domain.exceptions import ConcurrentModificationError
from remote_code_assistant.domain.models import ChangeSummary
from remote_code_assistant.server.sync_app import create_sync_app

AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def api(repo):
    service = make_service(repo)
    with TestClient(create_sync_app(service, TOKEN, max_request_bytes=1024)) as client:
        client.service = service
        yield client


def test_health_is_public_and_minimal(api):
    body = api.get("/health").json()
    assert body["status"] == "ok" and "repository" not in body


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong-token-xxxxxxxxxx"}, {"Authorization": TOKEN}])
@pytest.mark.parametrize("method,url", [("GET", "/api/v1/status"), ("GET", "/api/v1/status/details"), ("POST", "/api/v1/changes"),
                                        ("GET", "/api/v1/changes/abc")])
def test_api_requires_valid_token(api, headers, method, url):
    response = api.request(method, url, headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_status_and_change_set_round_trip(api, repo):
    write(repo, "README.md", "# changed\n")
    status = api.get("/api/v1/status", headers=AUTH).json()
    assert [f["path"] for f in status["files"]] == ["README.md"]
    assert "content" not in status["files"][0]

    created = api.post("/api/v1/changes", headers=AUTH, json={"include_untracked": True}).json()
    assert created["repository"]["name"] == "my-app"
    assert created["files"][0]["encoding"] == "base64"
    fetched = api.get(f"/api/v1/changes/{created['change_id']}", headers=AUTH).json()
    assert fetched == created
    assert api.get("/api/v1/changes/unknown", headers=AUTH).status_code == 404


def test_detailed_status_groups_share_the_snapshot_and_preserve_legacy_status(api, repo):
    write(repo, "README.md", "staged\n")
    git(repo, "add", "README.md")
    write(repo, "README.md", "staged and unstaged\n")
    write(repo, "untracked.txt", "new\n")
    (repo / "docs" / "guide.txt").unlink()
    git(repo, "mv", "src/api/old_route.py", "src/api/new_route.py")

    legacy = api.get("/api/v1/status", headers=AUTH).json()
    ChangeSummary.model_validate(legacy)
    assert "groups" not in legacy

    response = api.get("/api/v1/status/details", headers=AUTH)
    assert response.status_code == 200
    detail = response.json()
    assert {item["path"] for item in detail["summary"]["files"]} == {
        "README.md", "untracked.txt", "docs/guide.txt", "src/api/new_route.py",
    }
    assert detail["groups"] == {
        "staged": ["README.md", "src/api/new_route.py"],
        "unstaged": ["README.md", "docs/guide.txt"],
        "untracked": ["untracked.txt"],
        "renamed": ["src/api/new_route.py"],
        "deleted": ["docs/guide.txt"],
    }
    filtered = api.get("/api/v1/status/details?include_untracked=false", headers=AUTH).json()
    assert "untracked.txt" not in {item["path"] for item in filtered["summary"]["files"]}
    assert filtered["groups"]["untracked"] == []


def test_detailed_status_detects_older_server_without_changing_legacy_status(api, repo, monkeypatch):
    write(repo, "untracked.txt", "new\n")
    routes = [route for route in api.app.router.routes if route.path != "/api/v1/status/details"]
    monkeypatch.setattr(api.app.router, "routes", routes)
    client = HttpClient("http://testserver", TOKEN, http_client=api)
    assert client.detailed_status() is None
    assert [change.path for change in client.status().files] == ["untracked.txt"]


def test_detailed_status_groups_inferred_unstaged_rename(api, repo):
    (repo / "docs" / "guide.txt").rename(repo / "docs" / "manual.txt")
    detail = api.get("/api/v1/status/details", headers=AUTH).json()
    assert detail["groups"]["unstaged"] == ["docs/manual.txt"]
    assert detail["groups"]["untracked"] == ["docs/manual.txt"]
    assert detail["groups"]["renamed"] == ["docs/manual.txt"]
    assert detail["groups"]["deleted"] == []


def test_post_without_body_uses_defaults(api, repo):
    write(repo, "new.txt", "n")
    assert api.post("/api/v1/changes", headers=AUTH).json()["files"][0]["path"] == "new.txt"


def test_request_size_limit(api):
    response = api.post("/api/v1/changes", headers=AUTH, content=b"{" + b" " * 4096 + b"}")
    assert response.status_code == 413


def test_unknown_request_fields_are_rejected(api):
    response = api.post("/api/v1/changes", headers=AUTH, json={"path": "/etc/passwd"})
    assert response.status_code == 422


def test_concurrent_modification_maps_to_409(api, monkeypatch):
    def boom(*_args, **_kwargs):
        raise ConcurrentModificationError("busy")

    monkeypatch.setattr(api.service.builder, "build", boom)
    assert api.post("/api/v1/changes", headers=AUTH).status_code == 409


def test_openapi_and_docs_are_not_exposed(api):
    assert api.get("/openapi.json").status_code == 404
    assert api.get("/docs").status_code == 404
