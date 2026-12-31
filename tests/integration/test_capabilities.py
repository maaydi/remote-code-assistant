"""GET /api/v1/capabilities, the generic agent route and the checkpoint route (WS4, G11, G12)."""

import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import TOKEN, FakeAgent, copilot_agent_config, git, make_service, write
from fastapi.testclient import TestClient

from remote_code_assistant import __version__
from remote_code_assistant.config import AgentConfig
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.server.agents import (
    AgentRegistry,
    AgentStatus,
    ClaudeAgent,
    CodingAgent,
    CopilotAgent,
)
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


class NamedAgent(FakeAgent):
    """Modern adapter with a distinct identity and observable execution/probes."""

    def __init__(self, repo, name, **kwargs):
        super().__init__(repo, **kwargs)
        self.provider = name
        self.inspections = 0
        self.cancellations = []
        self.version = "1.0"

    @property
    def name(self):
        return self.provider

    def _probe_agent_cli(self):
        self.inspections += 1
        return AgentStatus(version=self.version)

    def prepare_arguments(self, prompt, model, *, allow_all=False, fusion_tier=None):
        return self.prepare(prompt, model, allow_all=allow_all, fusion_tier=fusion_tier)

    def execute(self, job_id, arguments, token, stop):
        return self.start(job_id, arguments, token, stop)

    def cancel(self, job_id):
        self.cancellations.append(job_id)
        super().cancel(job_id)


def multi_agent_server(repo, *, delay=0):
    agents = {name: NamedAgent(repo, name, delay=delay) for name in ("copilot", "claude")}
    registry = AgentRegistry()
    for agent in agents.values():
        registry.register(agent)
    configs = [AgentConfig(name=name, runtime="host") for name in agents]
    settings = {config.name: config.execution_settings() for config in configs}
    tokens = {"copilot": "copilot-job-secret", "claude": "claude-job-secret"}
    manager = JobManager(
        make_service(repo), agents["copilot"], settings["copilot"], tokens["copilot"],
        registry=registry, agent_settings=settings, agent_tokens=tokens,
    )
    return create_app(make_service(repo), TOKEN, jobs=manager, agents=configs), manager, agents


def await_job(api, job_id):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        response = api.get(f"/api/v1/jobs/{job_id}", headers=AUTH).json()
        if response["status"] in {"completed", "failed", "cancelled", "timeout"}:
            return response
        time.sleep(0.05)
    pytest.fail("job did not finish")


def server_with(repo, runtime, *, runtime_kind="host", token="dummy-token", enabled=True):
    settings = copilot_agent_config(enabled=enabled, runtime=runtime_kind)
    manager = JobManager(make_service(repo), CopilotAgent(runtime, settings), settings, token)
    return TestClient(create_app(make_service(repo), TOKEN, jobs=manager)), manager


def capabilities(api, **params):
    response = api.get("/api/v1/capabilities", headers=AUTH, params=params)
    assert response.status_code == 200, response.text
    return response.json()


# ------------------------------------------------------------------ the endpoint
def test_available_agents_lists_enabled_configuration_without_cli(repo, monkeypatch):
    settings = copilot_agent_config(enabled=True)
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
    app, manager, agents = multi_agent_server(repo)
    with TestClient(app) as api:
        response = api.post(
            "/api/v1/agents/claude/execute",
            headers=AUTH,
            json={"project": repo.name, "prompt": "test", "idempotency_key": "claude-test"},
        )

        assert response.status_code == 202, response.text
        assert response.json()["agent"] == "claude"
        assert await_job(api, response.json()["id"])["status"] == "completed"
        logs = api.get(f"/api/v1/jobs/{response.json()['id']}/logs", headers=AUTH).text
        assert "claude-job-secret" not in logs and "[REDACTED]" in logs
    assert agents["claude"].calls == 1 and agents["copilot"].calls == 0
    assert manager.list()[0].agent == "claude"


@pytest.mark.parametrize("cancel", [True, False])
def test_selected_agent_handles_cancel_and_timeout(repo, cancel):
    app, _, agents = multi_agent_server(repo, delay=30)
    with TestClient(app) as api:
        created = api.post(
            "/api/v1/agents/claude/execute", headers=AUTH,
            json={"project": repo.name, "prompt": "test", "idempotency_key": "stop", "timeout": 1},
        )
        assert created.status_code == 202, created.text
        job_id = created.json()["id"]
        deadline = time.monotonic() + 5
        while agents["claude"].process is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert agents["claude"].process is not None
        if cancel:
            api.post(f"/api/v1/jobs/{job_id}/cancel", headers=AUTH)
        assert await_job(api, job_id)["status"] == ("cancelled" if cancel else "timeout")
    assert job_id in agents["claude"].cancellations
    assert agents["copilot"].cancellations == []


def test_route_rejects_mismatched_body_and_missing_adapter(repo):
    app, manager, _ = multi_agent_server(repo)
    body = {"project": repo.name, "prompt": "task", "idempotency_key": "k", "agent": "copilot"}
    with TestClient(app) as api:
        response = api.post("/api/v1/agents/claude/execute", headers=AUTH, json=body)
        assert response.status_code == 400 and "must match" in response.json()["detail"]
    assert manager.list() == []
    with TestClient(create_app(
        make_service(repo), TOKEN, jobs=manager, agents=[AgentConfig(name="gemini")],
    )) as api:
        body.pop("agent")
        response = api.post("/api/v1/agents/gemini/execute", headers=AUTH, json=body)
        assert response.status_code == 400 and "no adapter" in response.json()["detail"]
    assert manager.list() == []


def test_multi_agent_capabilities_cache_and_refresh_each_adapter(repo):
    app, _, agents = multi_agent_server(repo)
    with TestClient(app) as api:
        first = capabilities(api)
        assert first["default_agent"] == "copilot"
        assert [agent["name"] for agent in first["agents"]] == ["copilot", "claude"]
        assert all(agent["available"] for agent in first["agents"])
        agents["claude"].version = "2.0"
        assert capabilities(api)["agents"][1]["version"] == "1.0"
        assert capabilities(api, refresh="true")["agents"][1]["version"] == "2.0"
    assert all(agent.inspections == 2 for agent in agents.values())


def test_agent_selection_preserves_project_lock_idempotency_and_provider_limits(repo):
    app, manager, agents = multi_agent_server(repo, delay=1)
    manager.agent_settings["claude"].max_timeout = 2
    manager.agent_settings["claude"].max_output_bytes = 8
    with TestClient(app) as api:
        body = {"project": repo.name, "prompt": "task", "idempotency_key": "shared"}
        invalid = api.post("/api/v1/agents/claude/execute", headers=AUTH, json={**body, "timeout": 3})
        assert invalid.status_code == 400 and "timeout exceeds" in invalid.json()["detail"]
        first = api.post("/api/v1/agents/claude/execute", headers=AUTH, json=body)
        assert first.status_code == 202, first.text
        job_id = first.json()["id"]
        replay = api.post("/api/v1/agents/claude/execute", headers=AUTH, json=body)
        assert replay.status_code == 202 and replay.json()["id"] == job_id
        mismatch = api.post("/api/v1/agents/copilot/execute", headers=AUTH, json=body)
        assert mismatch.status_code == 409 and "idempotency key" in mismatch.json()["detail"]
        blocked = api.post(
            "/api/v1/agents/copilot/execute", headers=AUTH, json={**body, "idempotency_key": "other"},
        )
        assert blocked.status_code == 409 and "already running for this project" in blocked.json()["detail"]
        assert await_job(api, job_id)["status"] == "completed"
        logs = "".join(api.get(f"/api/v1/jobs/{job_id}/logs", headers=AUTH).json()["lines"])
        assert logs == "Agent ve\n[output truncated by server]\n"
    assert agents["claude"].calls == 1 and agents["copilot"].calls == 0


def test_capabilities_report_disabled_and_unregistered_providers_without_probing(repo):
    configs = [AgentConfig(name="codex"), AgentConfig(name="gemini", enabled=False)]
    with TestClient(create_app(make_service(repo), TOKEN, agents=configs)) as api:
        response = capabilities(api)
    assert response["default_agent"] == "codex"
    by_name = {agent["name"]: agent for agent in response["agents"]}
    assert by_name["codex"]["enabled"] and not by_name["codex"]["available"]
    assert "no adapter" in by_name["codex"]["reason"]
    assert not by_name["gemini"]["enabled"] and not by_name["gemini"]["available"]


def test_capabilities_report_claude_short_version_and_missing_token(repo):
    claude_help = "--print --no-session-persistence --permission-prompts --allowedTools"
    cfg = AgentConfig(name="claude", runtime="docker").execution_settings()
    runtime = FakeRuntime(version="2.1.334 (Claude Code)", help_text=claude_help, requires_token=True)
    manager = JobManager(make_service(repo), ClaudeAgent(runtime, cfg), cfg, None)
    with TestClient(create_app(make_service(repo), TOKEN, jobs=manager, agents=[cfg])) as api:
        [agent] = capabilities(api)["agents"]
    assert agent["name"] == "claude"
    assert agent["version"] == "2.1.334"
    assert agent["available"] is False
    assert "ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN" in agent["reason"]

    manager_ready = JobManager(make_service(repo), ClaudeAgent(runtime, cfg), cfg, "sk-ant-ok")
    with TestClient(create_app(make_service(repo), TOKEN, jobs=manager_ready, agents=[cfg])) as api:
        [ready] = capabilities(api)["agents"]
    assert ready["available"] is True and ready["version"] == "2.1.334"


def test_execute_rejects_disabled_agent_with_conflict(repo):
    settings = copilot_agent_config(enabled=True)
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
    settings = copilot_agent_config(enabled=False, timeout=60, max_timeout=120, max_output_bytes=4096, max_jobs=7)
    with TestClient(create_app(make_service(repo), TOKEN, agents=[settings], tls=True)) as api:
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

    settings = copilot_agent_config(enabled=True)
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
    settings = copilot_agent_config(enabled=True, runtime="host")

    class Jobs:
        agent = CopilotAgent(runtime, settings)
        token = "dummy"

    service = CapabilityService(
        root=Path("/nowhere/project"), version="1", started_at=datetime.now(UTC), tls=False,
        jobs=Jobs(), agent_config=settings, agents=(settings,), cache_seconds=30, clock=lambda: now[0],
    )
    service.copilot()
    now[0] = 29
    service.copilot()
    assert runtime.inspections == 1
    now[0] = 31
    service.copilot()
    assert runtime.inspections == 2


# ------------------------------------------------------------- R6 Phase 3 contract
def test_agent_status_supports_available_and_missing_flags():
    available = AgentStatus(version="1.2.3")
    unavailable = AgentStatus(missing_flags=["--stream"], reason="missing option")

    assert available.is_available() is True
    assert bool(available) is True
    assert unavailable.is_available() is False
    assert bool(unavailable) is False


def test_agent_registry_registers_and_checks_modern_adapters():
    class ModernAgent(CodingAgent):
        @property
        def name(self):
            return "modern"

        def _probe_agent_cli(self):
            return AgentStatus(version="modern-1")

        def prepare_arguments(self, prompt, model, *, allow_all=False, fusion_tier=None):
            return "modern-1", [prompt]

        def execute(self, job_id, arguments, token, stop):
            raise AssertionError("not executed")

        def cancel(self, job_id):
            pass

        def finish(self, job_id):
            return []

    registry = AgentRegistry()
    assert registry.register(ModernAgent()) == "modern"
    assert registry.get("modern") is not None
    assert registry.list_agents() == ["modern"]
    assert registry.is_available("modern") is True


def test_copilot_adopts_modern_availability_contract_and_caches_it():
    runtime = FakeRuntime()
    agent = CopilotAgent(runtime, copilot_agent_config(enabled=True, runtime="host"))

    first = agent.is_available()
    second = agent.is_available()

    assert first is second
    assert first.available is True
    assert first.missing_flags == []
    assert runtime.inspections == 1


def test_configured_all_tools_uses_allow_all_and_checks_the_right_flag():
    runtime = FakeRuntime(help_text=ALL_FLAGS.replace("--allow-tool", "--allow-all"))
    agent = CopilotAgent(runtime, copilot_agent_config(allowed_tools="all"))
    assert agent.is_available().available
    _, arguments = agent.prepare_arguments("task", None)
    assert "--allow-all" in arguments
    assert not any(argument.startswith("--allow-tool") for argument in arguments)
    runtime.help_text = ALL_FLAGS
    with pytest.raises(ConfigurationError, match="--allow-all"):
        agent.prepare_arguments("task", None)


def test_registry_rejects_duplicates_and_does_not_hide_probe_failures(repo):
    registry = AgentRegistry()
    agent = NamedAgent(repo, "claude")
    registry.register(agent)
    with pytest.raises(ConfigurationError, match="already registered"):
        registry.register(agent)
    assert registry.get("unknown") is None and not registry.is_available("unknown")
    def broken_probe():
        raise RuntimeError("probe failed")

    agent._probe_agent_cli = broken_probe
    with pytest.raises(RuntimeError, match="probe failed"):
        registry.is_available("claude")


# ------------------------------------------------------------- generic agent route
def test_the_generic_agent_route_serves_copilot_and_rejects_other_names(repo):
    settings = copilot_agent_config(enabled=True)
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


def test_checkpoint_commits_and_the_old_commit_route_is_removed(repo):
    write(repo, "a.txt", "one")
    with TestClient(create_app(make_service(repo), TOKEN)) as api:
        body = _commit_body(api, repo)
        assert api.post("/api/v1/checkpoint", json=body).status_code == 401
        assert api.post("/api/v1/commit", json=body).status_code == 404
        done = api.post("/api/v1/checkpoint", headers=AUTH, json=body)
        assert done.status_code == 200, done.text
        assert "deprecation" not in done.headers
        assert git(repo, "status", "--porcelain") == ""

        write(repo, "b.txt", "two")
        legacy = api.post("/api/v1/commit", headers=AUTH, json=_commit_body(api, repo))
        assert legacy.status_code == 404


def test_checkpoint_errors_have_no_deprecation_header_and_old_commit_path_is_missing(repo):
    write(repo, "a.txt", "one")
    with TestClient(create_app(make_service(repo), TOKEN)) as api:
        body = _commit_body(api, repo)
        write(repo, "a.txt", "changed after the pull")
        response = api.post("/api/v1/checkpoint", headers=AUTH, json=body)
        assert response.status_code == 409
        assert "deprecation" not in response.headers
        assert api.post("/api/v1/commit", headers=AUTH, json=body).status_code == 404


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
