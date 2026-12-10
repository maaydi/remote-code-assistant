"""GET /api/v1/capabilities, the generic agent route and the checkpoint route (WS4, G11, G12)."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import TOKEN, FakeAgent, git, make_service, write
from fastapi.testclient import TestClient

from remote_code_assistant import __version__
from remote_code_assistant.config import AgentConfig, CopilotSettings
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.server.agents import CodingAgent, CopilotAgent
from remote_code_assistant.server.api import create_app
from remote_code_assistant.server.capabilities import CapabilityService, _short_version
from remote_code_assistant.server.jobs import JobManager

AUTH = {"Authorization": f"Bearer {TOKEN}"}
ALL_FLAGS = (
    "--prompt --allow-tool --no-ask-user --disable-builtin-mcps --no-auto-update --secret-env-vars --stream"
)


class FakeRuntime:
    """Stands in for a Docker/host runtime: reports whatever the test wants, counts inspections."""

    def __init__(self, *, version="copilot 9.9", help_text=ALL_FLAGS, error=None, requires_token=False):
        self.version = version
        self.help_text = help_text
        self.error = error
        self.requires_token = requires_token
        self.inspections = 0

    def inspect(self):
        self.inspections += 1
        if self.error is not None:
            raise self.error
        return self.version, self.help_text


def server_with(repo, runtime, *, runtime_kind="host", token="dummy-token", enabled=True):
    settings = CopilotSettings(enabled=enabled, runtime=runtime_kind)
    manager = JobManager(make_service(repo), CopilotAgent(runtime, settings), settings, token)
    return TestClient(create_app(make_service(repo), TOKEN, jobs=manager)), manager


def capabilities(api, **params):
    response = api.get("/api/v1/capabilities", headers=AUTH, params=params)
    assert response.status_code == 200, response.text
    return response.json()


# ------------------------------------------------------------------ the endpoint
def test_available_agents_lists_enabled_configuration_without_cli(repo, monkeypatch):
    settings = CopilotSettings(enabled=True)
    manager = JobManager(make_service(repo), FakeAgent(repo), settings, "dummy-token")
    agents = [
        AgentConfig(name="copilot", enabled=True),
        AgentConfig(name="claude", enabled=True),
        AgentConfig(name="gemini", enabled=False),
    ]

    with TestClient(create_app(make_service(repo), TOKEN, jobs=manager, agents=agents)) as api:
        response = api.get("/api/v1/agents/available", headers=AUTH)

    assert response.status_code == 200
    assert response.json() == ["copilot", "claude"]


def test_available_agents_requires_authentication(repo):
    with TestClient(create_app(make_service(repo), TOKEN, agents=[AgentConfig(name="claude")])) as api:
        assert api.get("/api/v1/agents/available").status_code == 401


def test_execute_accepts_enabled_non_copilot_agent(repo):
    settings = CopilotSettings(enabled=True)
    manager = JobManager(make_service(repo), FakeAgent(repo), settings, "dummy-token")
    with TestClient(create_app(
        make_service(repo), TOKEN, jobs=manager,
        agents=[AgentConfig(name="claude", enabled=True)],
    )) as api:
        response = api.post(
            "/api/v1/agents/claude/execute",
            headers=AUTH,
            json={"project": repo.name, "prompt": "test", "idempotency_key": "claude-test"},
        )

    assert response.status_code == 202


def test_execute_rejects_disabled_agent_with_conflict(repo):
    settings = CopilotSettings(enabled=True)
    manager = JobManager(make_service(repo), FakeAgent(repo), settings, "dummy-token")
    with TestClient(create_app(
        make_service(repo), TOKEN, jobs=manager,
        agents=[AgentConfig(name="claude", enabled=False)],
    )) as api:
        response = api.post(
            "/api/v1/agents/claude/execute",
            headers=AUTH,
            json={"project": repo.name, "prompt": "test", "idempotency_key": "claude-disabled"},
        )

    assert response.status_code == 409
    assert "not enabled" in response.json()["detail"]


def test_capabilities_require_authentication(repo):
    with TestClient(create_app(make_service(repo), TOKEN)) as api:
        assert api.get("/api/v1/capabilities").status_code == 401
        assert api.get("/api/v1/capabilities", headers={"Authorization": "Bearer wrong-token-0123456789"}).status_code == 401


def test_capabilities_when_the_agent_is_disabled(repo):
    with TestClient(create_app(make_service(repo), TOKEN)) as api:
        body = capabilities(api)
    assert body["version"] == __version__ and body["api_version"] == "v1"
    assert body["project"] == repo.name and body["default_agent"] == "copilot"
    assert body["tls"] is False
    assert body["limits"] == {"timeout": 1800, "max_timeout": 3600, "max_output_bytes": 2 * 1024 * 1024, "max_jobs": 1000,
                              "max_concurrent_jobs": 1}
    assert datetime.fromisoformat(body["started_at"]).tzinfo is not None
    [agent] = body["agents"]
    assert agent["name"] == "copilot" and agent["enabled"] is False and agent["available"] is False
    assert agent["version"] is None and agent["missing_flags"] == []
    assert "disabled" in agent["reason"]


def test_capabilities_report_the_configured_limits_and_tls(repo):
    settings = CopilotSettings(enabled=False, timeout=60, max_timeout=120, max_output_bytes=4096, max_jobs=7)
    with TestClient(create_app(make_service(repo), TOKEN, copilot=settings, tls=True)) as api:
        body = capabilities(api)
    assert body["tls"] is True
    assert body["limits"] == {
        "timeout": 60, "max_timeout": 120, "max_output_bytes": 4096, "max_jobs": 7, "max_concurrent_jobs": 1,
    }


def test_capabilities_for_an_available_agent(repo):
    # Real Copilot prints a notice under its version; only the number is reported.
    runtime = FakeRuntime(version="GitHub Copilot CLI 1.0.114.\nRun 'copilot update' to check for updates.")
    api, _ = server_with(repo, runtime, runtime_kind="docker")
    with api:
        [agent] = capabilities(api)["agents"]
    assert agent == {
        "name": "copilot", "enabled": True, "available": True, "version": "1.0.114",
        "runtime": "docker", "missing_flags": [], "reason": None,
    }


def test_capabilities_for_an_enabled_agent_that_cannot_be_inspected(repo):
    error = ConfigurationError(f"host Copilot CLI was not found in {repo} or {Path.home()}; install it")
    api, _ = server_with(repo, FakeRuntime(error=error))
    with api:
        [agent] = capabilities(api)["agents"]
    assert agent["enabled"] is True and agent["available"] is False and agent["version"] is None
    assert agent["runtime"] == "host"
    # The diagnosis survives, the server's directories do not.
    assert "was not found" in agent["reason"]
    assert str(repo) not in agent["reason"] and str(Path.home()) not in agent["reason"]
    assert "<project>" in agent["reason"]


def test_capabilities_name_the_options_an_installed_cli_lacks(repo):
    api, _ = server_with(repo, FakeRuntime(help_text="--prompt --allow-tool --stream"))
    with api:
        [agent] = capabilities(api)["agents"]
    assert agent["available"] is False and agent["version"] == "9.9"
    assert agent["missing_flags"] == ["--no-ask-user", "--disable-builtin-mcps", "--no-auto-update", "--secret-env-vars"]
    assert agent["reason"]


def test_capabilities_say_so_when_the_docker_agent_has_no_token(repo):
    api, _ = server_with(repo, FakeRuntime(requires_token=True), runtime_kind="docker", token=None)
    with api:
        [agent] = capabilities(api)["agents"]
    assert agent["available"] is False and "COPILOT_GITHUB_TOKEN" in agent["reason"]


def test_capabilities_never_contain_secrets(repo):
    error = ConfigurationError("cannot start: token dummy-token-value was rejected")
    api, _ = server_with(repo, FakeRuntime(error=error), token="dummy-token-value")
    with api:
        response = api.get("/api/v1/capabilities", headers=AUTH)
    assert "dummy-token-value" not in response.text and TOKEN not in response.text
    assert "[REDACTED]" in response.text


def test_a_broken_probe_is_reported_not_raised(repo):
    class Broken(CodingAgent):
        def check(self):
            raise RuntimeError(f"boom at {repo}")

        prepare = start = cancel = finish = None

    settings = CopilotSettings(enabled=True)
    manager = JobManager(make_service(repo), Broken(), settings, "dummy-token")
    with TestClient(create_app(make_service(repo), TOKEN, jobs=manager)) as api:
        [agent] = capabilities(api)["agents"]
    assert agent["available"] is False and "RuntimeError" in agent["reason"] and str(repo) not in agent["reason"]


def test_a_long_reason_is_truncated(repo):
    api, _ = server_with(repo, FakeRuntime(error=ConfigurationError("x " * 500)))
    with api:
        [agent] = capabilities(api)["agents"]
    assert len(agent["reason"]) <= 300 and agent["reason"].endswith("...")


@pytest.mark.parametrize("text, expected", [
    ("GitHub Copilot CLI 1.0.114.\nRun 'copilot update' to check for updates.", "1.0.114"),
    ("copilot 9.9", "9.9"),
    ("fake 1", "fake 1"),
    ("  \n  ", None),
    (None, None),
    ("x" * 200, "x" * 60),
])
def test_agent_versions_are_reduced_to_one_short_line(text, expected):
    assert _short_version(text) == expected


# --------------------------------------------------------------------- caching
def test_the_agent_probe_is_cached_until_refresh_is_requested(repo):
    runtime = FakeRuntime()
    api, _ = server_with(repo, runtime)
    with api:
        capabilities(api)
        capabilities(api)
        assert runtime.inspections == 1
        runtime.version = "copilot 10.0"
        assert capabilities(api)["agents"][0]["version"] == "9.9"
        assert capabilities(api, refresh="true")["agents"][0]["version"] == "10.0"
        assert runtime.inspections == 2


def test_the_cache_expires():
    now = [0.0]
    runtime = FakeRuntime()
    settings = CopilotSettings(enabled=True, runtime="host")

    class Jobs:
        agent = CopilotAgent(runtime, settings)
        token = "dummy"

    service = CapabilityService(
        root=Path("/nowhere/project"), version="1", started_at=datetime.now(UTC), tls=False,
        jobs=Jobs(), settings=settings, cache_seconds=30, clock=lambda: now[0],
    )
    service.copilot()
    now[0] = 29
    service.copilot()
    assert runtime.inspections == 1
    now[0] = 31
    service.copilot()
    assert runtime.inspections == 2


# ------------------------------------------------------------- generic agent route
def test_the_generic_agent_route_serves_copilot_and_rejects_other_names(repo):
    settings = CopilotSettings(enabled=True)
    agent = FakeAgent(repo)
    manager = JobManager(make_service(repo), agent, settings, None)
    body = {"project": repo.name, "prompt": "task", "idempotency_key": "k", "dry_run": True}
    with TestClient(create_app(make_service(repo), TOKEN, jobs=manager)) as api:
        assert api.post("/api/v1/agents/copilot/execute", json=body).status_code == 401
        assert api.post("/api/v1/agents/other/execute", json=body).status_code == 401
        unknown = api.post("/api/v1/agents/other/execute", headers=AUTH, json=body)
        assert unknown.status_code == 404 and unknown.json() == {"detail": "unknown agent: other"}
        assert api.post("/api/v1/agents/copilot/execute", headers=AUTH, json=body).status_code == 202
        assert len(manager.jobs) == 1  # the rejected name started nothing


def test_the_generic_agent_route_reports_a_disabled_agent_as_503(repo):
    body = {"project": repo.name, "prompt": "task", "idempotency_key": "k"}
    with TestClient(create_app(make_service(repo), TOKEN)) as api:
        assert api.post("/api/v1/agents/copilot/execute", headers=AUTH, json=body).status_code == 503


# ------------------------------------------------------------------- checkpoint
def _commit_body(api, repo):
    summary = api.get("/api/v1/status", headers=AUTH).json()
    return {"project": repo.name, "message": "Remote work", "head": summary["repository"]["head"], "files": summary["files"]}


def test_checkpoint_commits_and_the_legacy_commit_route_still_answers_with_a_deprecation_header(repo):
    write(repo, "a.txt", "one")
    with TestClient(create_app(make_service(repo), TOKEN)) as api:
        body = _commit_body(api, repo)
        assert api.post("/api/v1/checkpoint", json=body).status_code == 401
        assert api.post("/api/v1/commit", json=body).status_code == 401
        done = api.post("/api/v1/checkpoint", headers=AUTH, json=body)
        assert done.status_code == 200, done.text
        assert "deprecation" not in done.headers
        assert git(repo, "status", "--porcelain") == ""

        write(repo, "b.txt", "two")
        legacy = api.post("/api/v1/commit", headers=AUTH, json=_commit_body(api, repo))
        assert legacy.status_code == 200, legacy.text
        assert legacy.headers["deprecation"] == "true"
        assert "/api/v1/checkpoint" in legacy.headers["link"] and 'rel="successor-version"' in legacy.headers["link"]


def test_the_deprecation_header_is_also_sent_with_legacy_errors(repo):
    write(repo, "a.txt", "one")
    with TestClient(create_app(make_service(repo), TOKEN)) as api:
        body = _commit_body(api, repo)
        write(repo, "a.txt", "changed after the pull")
        for path, deprecated in (("/api/v1/commit", True), ("/api/v1/checkpoint", False)):
            response = api.post(path, headers=AUTH, json=body)
            assert response.status_code == 409
            assert ("deprecation" in response.headers) is deprecated


def test_the_client_uses_the_checkpoint_route(repo):
    from remote_code_assistant.client.http import HttpClient
    from remote_code_assistant.models import CommitRequest

    write(repo, "a.txt", "one")
    app = create_app(make_service(repo), TOKEN)
    paths = []

    @app.middleware("http")
    async def record(request, call_next):
        paths.append(request.url.path)
        return await call_next(request)

    summary = TestClient(app).get("/api/v1/status", headers=AUTH).json()
    request = CommitRequest.model_validate(
        {"project": repo.name, "message": "m", "head": summary["repository"]["head"], "files": summary["files"]},
    )
    with HttpClient("http://testserver", TOKEN, http_client=TestClient(app)) as client:
        client.commit(request)
    assert paths[-1] == "/api/v1/checkpoint"


def test_checkpoint_runs_server_hooks_unless_no_verify_is_requested(repo):
    from remote_code_assistant.client.http import HttpClient
    from remote_code_assistant.domain.exceptions import ServerError
    from remote_code_assistant.models import CommitRequest

    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_bytes(b"#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    write(repo, "a.txt", "one")
    app = create_app(make_service(repo), TOKEN)
    bodies = []

    @app.middleware("http")
    async def record(request, call_next):
        if request.url.path == "/api/v1/checkpoint":
            bodies.append(await request.json())
        return await call_next(request)

    api = TestClient(app)
    head = git(repo, "rev-parse", "HEAD").strip()
    with HttpClient("http://testserver", TOKEN, http_client=api) as client:
        request = CommitRequest.model_validate(_commit_body(api, repo))
        with pytest.raises(ServerError, match="git commit failed"):
            client.commit(request)
        assert git(repo, "rev-parse", "HEAD").strip() == head
        assert "no_verify" not in bodies[-1]  # omitted by default so older servers still accept the request

        client.commit(request.model_copy(update={"no_verify": True}))
    assert bodies[-1]["no_verify"] is True
    assert git(repo, "rev-parse", "HEAD").strip() != head
    assert git(repo, "status", "--porcelain") == ""
