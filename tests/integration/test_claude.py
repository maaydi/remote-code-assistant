"""Integration tests for the built-in Claude Code agent, runtime env, and token redaction."""

from __future__ import annotations

import json
import sys
import time

import pytest
from conftest import TOKEN, make_service
from fastapi.testclient import TestClient

from remote_code_assistant.config import AgentConfig, Settings
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.server.agents import ClaudeAgent
from remote_code_assistant.server.api import create_app
from remote_code_assistant.server.factory import RuntimeFactory
from remote_code_assistant.server.jobs import JobManager
from remote_code_assistant.server.operations import build_server_operations
from remote_code_assistant.server.projects import ProjectSpec
from remote_code_assistant.server.runtime import DockerRuntime, HostRuntime, create_runtime

AUTH = {"Authorization": f"Bearer {TOKEN}"}
CLAUDE_HELP = (
    "--print --no-session-persistence --permission-prompts "
    "--allowedTools --dangerously-skip-permissions --model"
)


def claude_agent_config(**overrides: object) -> AgentConfig:
    return AgentConfig.model_validate({"name": "claude", **overrides}).execution_settings()


class FakeClaudeHostRuntime(HostRuntime):
    def __init__(self, repo, settings, *, token_env="ANTHROPIC_API_KEY", delay=0):
        super().__init__(repo, settings, token_env=token_env)
        self.delay = delay

    def inspect(self):
        self.executable = sys.executable
        return "2.1.334 (Claude Code)", CLAUDE_HELP

    def start(self, job_id, arguments, token, stop):
        script = (
            "import json,os,pathlib,sys,time; "
            "assert 'RCA_TOKEN' not in os.environ and 'GIT_SYNC_TOKEN' not in os.environ; "
            "pathlib.Path('claude-args.json').write_text(json.dumps(sys.argv[1:])); "
            f"print(os.environ.get({self.token_env!r}, 'no-token'), flush=True); "
            f"time.sleep({self.delay})"
        )
        return super().start(job_id, ["-c", script, *arguments], token, stop)


def wait_job(api, job_id):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        job = api.get(f"/api/v1/jobs/{job_id}", headers=AUTH).json()
        if job["status"] in {"completed", "failed", "timeout", "cancelled"}:
            return job
        time.sleep(0.05)
    pytest.fail("job did not finish")


def test_claude_docker_runtime_sets_claude_config_dir_without_copilot_home(repo):
    runtime = DockerRuntime(repo, claude_agent_config(enabled=True), token_env="ANTHROPIC_API_KEY")
    base = runtime._base(network=True)
    assert "CLAUDE_CONFIG_DIR=/tmp/claude" in base
    assert not any("COPILOT_HOME" in item for item in base)


def test_claude_host_runtime_errors_name_claude(repo, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _: None)
    with pytest.raises(ConfigurationError, match="host Claude CLI was not found"):
        HostRuntime(repo, claude_agent_config(runtime="host")).inspect()

    if sys.platform == "win32":
        wrapper = repo.parent / "claude.cmd"
        wrapper.write_text("@echo off\n", encoding="utf-8")
        monkeypatch.setattr("shutil.which", lambda _: str(wrapper))
        with pytest.raises(ConfigurationError, match="native claude.exe"):
            HostRuntime(repo, claude_agent_config(runtime="host")).inspect()


def test_claude_token_requirement_for_docker_jobs(repo):
    service = make_service(repo)
    cfg = claude_agent_config(enabled=True)
    manager = JobManager(service, ClaudeAgent(DockerRuntime(repo, cfg), cfg), cfg, None)
    request = {"project": repo.name, "prompt": "test", "idempotency_key": "no-claude-token"}
    with TestClient(create_app(service, TOKEN, jobs=manager, agents=[cfg])) as api:
        response = api.post("/api/v1/agents/claude/execute", headers=AUTH, json=request)
        assert response.status_code == 400
        assert "ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN" in response.json()["detail"]


@pytest.mark.parametrize("token_env,secret", [
    ("ANTHROPIC_API_KEY", "sk-ant-secret-0123456789"),
    ("CLAUDE_CODE_OAUTH_TOKEN", "oauth-secret-0123456789"),
])
def test_claude_job_executes_passes_flags_and_redacts_token(repo, token_env, secret):
    service = make_service(repo)
    cfg = claude_agent_config(enabled=True, runtime="host")
    runtime = FakeClaudeHostRuntime(repo, cfg, token_env=token_env)
    manager = JobManager(service, ClaudeAgent(runtime, cfg), cfg, secret)
    with TestClient(create_app(service, TOKEN, jobs=manager, agents=[cfg])) as api:
        response = api.post(
            "/api/v1/agents/claude/execute",
            headers=AUTH,
            json={
                "project": repo.name,
                "prompt": "add tests",
                "model": "sonnet",
                "allow_all": True,
                "idempotency_key": f"claude-{token_env}",
            },
        )
        assert response.status_code == 202, response.text
        job = wait_job(api, response.json()["id"])
        assert job["status"] == "completed"
        assert job["agent"] == "claude"
        logs = "".join(api.get(f"/api/v1/jobs/{job['id']}/logs", headers=AUTH).json()["lines"])
        assert secret not in logs and "[REDACTED]" in logs
    recorded = json.loads((repo / "claude-args.json").read_text(encoding="utf-8"))
    assert recorded == [
        "--print",
        "--no-session-persistence",
        "--permission-prompts=none",
        "--dangerously-skip-permissions",
        "--model",
        "sonnet",
        "--",
        "add tests",
    ]


def test_runtime_factory_wires_claude_and_default_agent_preference(repo, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-factory-secret")
    settings = Settings(
        server={"projects_root": repo.parent, "persist": False, "audit_log": False},
        execution={"enabled_agents": "copilot,claude", "default_agent": "claude"},
    )
    ops = build_server_operations(settings, repo.parent, TOKEN)
    factory = RuntimeFactory(settings, TOKEN, ops, repo.parent)
    runtime = factory(ProjectSpec(repo.name, repo))
    assert runtime.default_agent == "claude"
    assert runtime.jobs is not None
    assert runtime.jobs.registry.list_agents() == ["copilot", "claude"]
    assert factory.agent_token_envs["claude"] == "ANTHROPIC_API_KEY"
    assert factory.agent_tokens["claude"] == "sk-ant-factory-secret"
    assert isinstance(create_runtime(repo, claude_agent_config(runtime="docker")), DockerRuntime)


def test_factory_redacts_both_claude_credentials_from_host_output_and_diagnostics(repo, monkeypatch):
    api_key, oauth_token = "claude-test-key", "claude-test-oauth"
    monkeypatch.setenv("ANTHROPIC_API_KEY", api_key)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", oauth_token)

    class StubHostRuntime(FakeClaudeHostRuntime):
        fail_inspection = False

        def inspect(self):
            if self.fail_inspection:
                raise ConfigurationError(f"credential check: {api_key}, {oauth_token}")
            return super().inspect()

        def start(self, job_id, arguments, token, stop):
            assert token == api_key
            script = (
                "import os,sys; "
                "secrets = '\\n'.join(os.environ[key] for key in "
                "('ANTHROPIC_API_KEY', 'CLAUDE_CODE_OAUTH_TOKEN')); "
                "sys.stdout.buffer.write(b'.' * 4095 + secrets.encode('utf-8'))"
            )
            return HostRuntime.start(self, job_id, ["-c", script], token, stop)

    host = StubHostRuntime(repo, claude_agent_config(runtime="host"))

    def stub_host_only(root, config, **kwargs):
        return host if config.runtime == "host" else create_runtime(root, config, **kwargs)

    monkeypatch.setattr("remote_code_assistant.server.factory.create_runtime", stub_host_only)
    settings = Settings(
        server={"projects_root": repo.parent, "persist": False, "audit_log": False},
        execution={"enabled_agents": "claude,copilot", "default_agent": "claude"},
        agents={"claude": {"runtime": "host"}},
    )
    ops = build_server_operations(settings, repo.parent, TOKEN)
    runtime = RuntimeFactory(settings, TOKEN, ops, repo.parent)(ProjectSpec(repo.name, repo))
    request = {"project": repo.name, "prompt": "test", "idempotency_key": "claude-output"}
    path = "/api/v1/agents/claude/execute"
    with TestClient(create_app(runtime.service, TOKEN, jobs=runtime.jobs, agents=[runtime.settings])) as api:
        response = api.post(path, headers=AUTH, json=request)
        assert response.status_code == 202, response.text
        job = wait_job(api, response.json()["id"])
        assert job["status"] == "completed"
        logs = "".join(api.get(f"/api/v1/jobs/{job['id']}/logs", headers=AUTH).json()["lines"])
        assert logs.endswith("." * 4095 + "[REDACTED]\n[REDACTED]")

        host.fail_inspection = True
        response = api.post(path, headers=AUTH, json={**request, "idempotency_key": "claude-error"})
        assert response.status_code == 202, response.text
        job = wait_job(api, response.json()["id"])
        assert job["status"] == "failed"
        assert job["error"] == "credential check: [REDACTED], [REDACTED]"
        [agent] = api.get("/api/v1/capabilities", headers=AUTH).json()["agents"]
        assert agent["reason"] == job["error"]
