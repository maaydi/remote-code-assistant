import base64
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from urllib.parse import quote

import pytest
from conftest import TOKEN, FakeAgent, copilot_agent_config, make_service
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from remote_code_assistant.cli.main import app
from remote_code_assistant.client.commands import default_registry
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.domain.enums import FusionTier
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.models import ClientMetadata
from remote_code_assistant.server.agents import CopilotAgent
from remote_code_assistant.server.api import create_app
from remote_code_assistant.server.jobs import JobManager
from remote_code_assistant.server.runtime import DockerRuntime, HostRuntime, create_runtime

AUTH = {"Authorization": f"Bearer {TOKEN}"}


class FakeHostRuntime(HostRuntime):
    def __init__(self, repo, settings, *, delay=0):
        super().__init__(repo, settings)
        self.delay = delay

    def inspect(self):
        self.executable = sys.executable
        return "fake host", (
            "--prompt --allow-tool --no-ask-user --disable-builtin-mcps "
            "--no-auto-update --secret-env-vars --stream --model --allow-all --fusion-tier"
        )

    def start(self, job_id, arguments, token, stop):
        script = (
            "import json,os,pathlib,sys,time; "
            "assert pathlib.Path(os.environ['COPILOT_HOME'], 'login.marker').is_file(); "
            "assert 'RCA_TOKEN' not in os.environ and 'GIT_SYNC_TOKEN' not in os.environ; "
            "assert pathlib.Path('.git').exists(); "
            "pathlib.Path('host-result.json').write_text(json.dumps(sys.argv[1:])); "
            "print('host output', flush=True); "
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


@pytest.mark.parametrize("exit_code,expected", [(0, "completed"), (7, "failed")])
def test_job_idempotency_output_redaction_and_snapshot(repo, exit_code, expected):
    service = make_service(repo)
    agent = FakeAgent(repo, code=exit_code)
    settings = copilot_agent_config(enabled=True)
    manager = JobManager(service, agent, settings, "REDACTED")
    request = {"project": repo.name, "prompt": "make changes", "idempotency_key": "one"}
    with TestClient(create_app(service, TOKEN, jobs=manager)) as api:
        assert api.post("/api/v1/agents/copilot/execute", json=request).status_code == 401
        first = api.post("/api/v1/agents/copilot/execute", headers=AUTH, json=request)
        assert first.status_code == 202
        job_id = first.json()["id"]
        duplicate = api.post("/api/v1/agents/copilot/execute", headers=AUTH, json=request)
        assert duplicate.json()["id"] == job_id
        assert api.post(
            "/api/v1/agents/copilot/execute", headers=AUTH,
            json={**request, "prompt": "different"},
        ).status_code == 409
        job = wait_job(api, job_id)
        assert job["status"] == expected
        assert job["exit_code"] == exit_code
        # Additive fields (3.0): agent name and timings; the legacy route still serves them.
        assert job["agent"] == "copilot"
        assert job["created_at"] and job["finished_at"] and job["finished_at"] >= job["created_at"]
        assert any(item["path"] == "new.txt" for item in job["changes"]["files"])
        snapshot = api.get(f"/api/v1/changes/{job['change_id']}", headers=AUTH)
        assert snapshot.status_code == 200
        logs = api.get(f"/api/v1/jobs/{job_id}/logs", headers=AUTH).json()
        output = "".join(logs["lines"])
        assert "[REDACTED]" in output
        replay = api.get(f"/api/v1/jobs/{job_id}/logs?offset=4", headers=AUTH).json()
        assert "".join(replay["lines"]) == output[4:]
        assert replay["next_offset"] == len(output)
        assert api.get(f"/api/v1/jobs/{job_id}/logs?offset=99999", headers=AUTH).status_code == 400
        assert agent.calls == 1


def test_agent_output_redacts_literal_token_but_not_encoded_form(repo):
    token = "fake-copilot-token/+=1234567890"
    encoded = [base64.b64encode(token.encode()).decode(), quote(token, safe="")]

    class EchoAgent(FakeAgent):
        def start(self, job_id, arguments, agent_token, stop):
            script = f"print({agent_token!r}); print({encoded[0]!r}); print({encoded[1]!r})"
            self.process = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE)
            return self.process

    service = make_service(repo)
    manager = JobManager(service, EchoAgent(repo), copilot_agent_config(enabled=True), token)
    with TestClient(create_app(service, TOKEN, jobs=manager)) as api:
        response = api.post(
            "/api/v1/agents/copilot/execute", headers=AUTH,
            json={"project": repo.name, "prompt": "test", "idempotency_key": "redaction"},
        )
        assert response.status_code == 202
        job_id = response.json()["id"]
        assert wait_job(api, job_id)["status"] == "completed"
        output = "".join(api.get(f"/api/v1/jobs/{job_id}/logs", headers=AUTH).json()["lines"])
        assert token not in output
        assert "[REDACTED]" in output
        assert all(value in output for value in encoded)  # Encoded secrets are not redacted.


@pytest.mark.parametrize("cancel", [True, False])
def test_cancel_and_timeout_stop_execution(repo, cancel):
    service = make_service(repo)
    agent = FakeAgent(repo, delay=20)
    settings = copilot_agent_config(enabled=True, timeout=1)
    manager = JobManager(service, agent, settings, "dummy-token")
    request = {"project": repo.name, "prompt": "test", "idempotency_key": "slow"}
    with TestClient(create_app(service, TOKEN, jobs=manager)) as api:
        job_id = api.post("/api/v1/agents/copilot/execute", headers=AUTH, json=request).json()["id"]
        if cancel:
            deadline = time.monotonic() + 5
            while agent.process is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert agent.process is not None
            assert api.post(
                "/api/v1/agents/copilot/execute", headers=AUTH,
                json={**request, "idempotency_key": "other"},
            ).status_code == 409
            assert api.post(f"/api/v1/jobs/{job_id}/cancel", headers=AUTH).status_code == 200
        job = wait_job(api, job_id)
        assert job["status"] == ("cancelled" if cancel else "timeout")
        assert agent.process.poll() is not None


def test_dry_run_does_not_start_agent(repo):
    service = make_service(repo)
    agent = FakeAgent(repo)
    manager = JobManager(service, agent, copilot_agent_config(enabled=True), None)
    request = {"project": repo.name, "prompt": "test", "idempotency_key": "dry", "dry_run": True}
    with TestClient(create_app(service, TOKEN, jobs=manager)) as api:
        job_id = api.post("/api/v1/agents/copilot/execute", headers=AUTH, json=request).json()["id"]
        assert wait_job(api, job_id)["status"] == "completed"
        assert agent.calls == 0


def test_token_requirement_is_not_removed_for_docker_jobs(repo):
    service = make_service(repo)
    manager = JobManager(service, FakeAgent(repo), copilot_agent_config(enabled=True), None)
    request = {"project": repo.name, "prompt": "test", "idempotency_key": "no-token"}
    with TestClient(create_app(service, TOKEN, jobs=manager)) as api:
        response = api.post("/api/v1/agents/copilot/execute", headers=AUTH, json=request)
        assert response.status_code == 400
        assert "COPILOT_GITHUB_TOKEN" in response.json()["detail"]
        assert api.post(
            "/api/v1/agents/copilot/execute", headers=AUTH, json={**request, "runtime": "host"},
        ).status_code == 422


@pytest.mark.parametrize("delay,cancel,expected,options", [
    (0, False, "completed", {}),
    (0, False, "completed", {"model": "fusion", "allow_all": True, "fusion_tier": "high"}),
    (20, True, "cancelled", {}),
    (20, False, "timeout", {}),
])
def test_host_jobs_use_existing_profile_and_live_repository(repo, tmp_path, monkeypatch, delay, cancel, expected, options):
    import json

    profile = tmp_path / "copilot-profile"
    profile.mkdir()
    (profile / "login.marker").write_text("fake cached login")
    monkeypatch.setenv("COPILOT_HOME", str(profile))
    monkeypatch.setenv("RCA_TOKEN", TOKEN)
    monkeypatch.setenv("GIT_SYNC_TOKEN", TOKEN)
    for name in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    settings = copilot_agent_config(enabled=True, runtime="host", timeout=2)
    runtime = FakeHostRuntime(repo, settings, delay=delay)
    service = make_service(repo)
    manager = JobManager(service, CopilotAgent(runtime, settings), settings, None)
    request = {
        "project": repo.name, "prompt": 'literal "quoted" text & echo should-not-run',
        "idempotency_key": "host",
        **options,
    }
    with TestClient(create_app(service, TOKEN, jobs=manager)) as api:
        response = api.post("/api/v1/agents/copilot/execute", headers=AUTH, json=request)
        assert response.status_code == 202, response.text
        job_id = response.json()["id"]
        if cancel:
            deadline = time.monotonic() + 5
            while not (repo / "host-result.json").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert (repo / "host-result.json").exists()
            api.post(f"/api/v1/jobs/{job_id}/cancel", headers=AUTH)
        job = wait_job(api, job_id)
        assert job["status"] == expected, job
        args = json.loads((repo / "host-result.json").read_text())
        assert f"--prompt={request['prompt']}" in args
        if options:
            assert {"--model=fusion", "--allow-all", "--fusion-tier=high"} <= set(args)
            assert not any(arg.startswith("--allow-tool") for arg in args)
        else:
            assert "--allow-tool=write" in args
            assert "--allow-all" not in args
            assert not any(arg.startswith("--fusion-tier") for arg in args)
        snapshot = api.get(f"/api/v1/changes/{job['change_id']}", headers=AUTH)
        assert snapshot.status_code == 200
        assert any(item["path"] == "host-result.json" for item in snapshot.json()["files"])
        assert not runtime.processes


def test_host_inspection_and_runtime_selection(repo, monkeypatch):
    inspected = []
    monkeypatch.setattr("remote_code_assistant.server.runtime.shutil.which", lambda executable: sys.executable)

    def inspect(command, **kwargs):
        inspected.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout="fake help", stderr="")

    monkeypatch.setattr(subprocess, "run", inspect)
    settings = copilot_agent_config(runtime="host", executable="custom-copilot")
    runtime = create_runtime(repo, settings)
    assert isinstance(runtime, HostRuntime)
    assert not runtime.requires_token
    assert runtime.inspect() == ("fake help", "fake help")
    assert [command[1] for command, _ in inspected] == ["--version", "--help"]
    assert all(kwargs["cwd"] == repo for _, kwargs in inspected)
    assert isinstance(create_runtime(repo, copilot_agent_config()), DockerRuntime)


def test_missing_host_executable_fails_explicitly(repo, monkeypatch):
    monkeypatch.setattr("remote_code_assistant.server.runtime.shutil.which", lambda executable: None)
    with pytest.raises(ConfigurationError, match="host Copilot CLI was not found"):
        HostRuntime(repo, copilot_agent_config(runtime="host")).inspect()


def test_host_runtime_passes_provider_specific_token_without_copilot_credentials(repo, monkeypatch):
    monkeypatch.delenv("COPILOT_GITHUB_TOKEN", raising=False)
    runtime = create_runtime(repo, copilot_agent_config(runtime="host"), token_env="CLAUDE_TOKEN")
    runtime.executable = sys.executable
    process = runtime.start(
        "b" * 32,
        ["-c", "import os; print(os.environ['CLAUDE_TOKEN']); print('COPILOT_GITHUB_TOKEN' in os.environ)"],
        "provider-secret", threading.Event(),
    )
    try:
        output, _ = process.communicate(timeout=10)
        assert process.returncode == 0
        assert output.splitlines() == [b"provider-secret", b"False"]
    finally:
        runtime.finish("b" * 32)


def test_host_cancellation_stops_child_processes(repo):
    runtime = HostRuntime(repo, copilot_agent_config(runtime="host"))
    runtime.executable = sys.executable
    child = (
        "import pathlib,time; pathlib.Path('child.ready').write_text('ready'); "
        "time.sleep(3); pathlib.Path('child.survived').write_text('unexpected')"
    )
    parent = (
        "import subprocess,sys,time; "
        f"subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(20)"
    )
    job_id = "f" * 32
    process = runtime.start(job_id, ["-c", parent], "", threading.Event())
    try:
        deadline = time.monotonic() + 5
        while not (repo / "child.ready").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (repo / "child.ready").exists()
        runtime.cancel(job_id)
        process.wait(timeout=5)
        time.sleep(3.2)
        assert not (repo / "child.survived").exists()
    finally:
        if process.poll() is None:
            runtime.cancel(job_id)
            process.wait(timeout=5)
        if process.stdout is not None:
            process.stdout.close()
        runtime.finish(job_id)


@pytest.mark.skipif(os.name != "nt", reason="Windows shell wrappers")
def test_host_windows_shell_wrappers_are_rejected(repo, monkeypatch):
    monkeypatch.setattr("remote_code_assistant.server.runtime.shutil.which", lambda executable: r"C:\npm\copilot.cmd")
    with pytest.raises(ConfigurationError, match="native copilot.exe"):
        HostRuntime(repo, copilot_agent_config(runtime="host")).inspect()


@pytest.mark.parametrize("options,expected", [
    ([], (None, False, None)),
    (["--agent", "copilot", "--model", "fusion", "--allow-all", "--fusion-tier", "high"],
     ("fusion", True, FusionTier.HIGH)),
])
def test_scriptable_run_dry_run_preserves_prompt(repo, monkeypatch, options, expected):
    service = make_service(repo)
    agent = FakeAgent(repo)
    manager = JobManager(service, agent, copilot_agent_config(enabled=True), None)
    server_app = create_app(service, TOKEN, jobs=manager)
    bodies = []

    @server_app.middleware("http")
    async def record_body(request, call_next):
        if request.method == "POST":
            bodies.append(await request.json())
        return await call_next(request)

    with HttpClient(
        "http://testserver", TOKEN, metadata=ClientMetadata(project=repo.name),
        http_client=TestClient(server_app),
    ) as connection:
        @contextmanager
        def fake_context(settings):
            yield CommandContext(connection, repo.parent, default_registry())

        monkeypatch.setattr("remote_code_assistant.cli.main.open_context", fake_context)
        result = CliRunner().invoke(app, [
            "run", "--prompt", 'Quoted "task"\nsecond line', "--dry-run", *options,
        ])
        assert result.exit_code == 0, result.output
        assert "Dry run:" in result.output
        assert next(iter(manager.jobs.values())).request.prompt == 'Quoted "task"\nsecond line'
        assert agent.calls == 0
        assert agent.prepared_options == expected
        if options:
            assert bodies[0]["allow_all"] is True and bodies[0]["fusion_tier"] == "high"
        else:
            assert "allow_all" not in bodies[0] and "fusion_tier" not in bodies[0]


def test_api_rejects_invalid_fusion_tiers_before_starting_a_job(repo):
    service = make_service(repo)
    agent = FakeAgent(repo)
    manager = JobManager(service, agent, copilot_agent_config(enabled=True), None)
    with TestClient(create_app(service, TOKEN, jobs=manager)) as api:
        for options in (
            {"model": "fusion", "fusion_tier": "invalid"},
            {"fusion_tier": "high"},
            {"model": "other", "fusion_tier": "high"},
        ):
            response = api.post(
                "/api/v1/agents/copilot/execute", headers=AUTH,
                json={"project": repo.name, "prompt": "task", "idempotency_key": "invalid", **options},
            )
            assert response.status_code == 422, response.text
    assert not manager.jobs


def test_cli_capabilities_and_arguments_are_checked(repo):
    class Runtime:
        def inspect(self):
            return "version", (
                "--prompt --allow-tool --trust-folder --no-ask-user --disable-builtin-mcps "
                "--no-auto-update --secret-env-vars --stream"
            )

    agent = CopilotAgent(Runtime(), copilot_agent_config())
    _, args = agent.prepare('one"; dangerous command', None)
    assert '--prompt=one"; dangerous command' in args
    assert "--allow-tool=write" in args
    with pytest.raises(ConfigurationError, match="--model"):
        agent.prepare("test", "model")
    with pytest.raises(ConfigurationError, match="--allow-all"):
        agent.prepare("test", None, allow_all=True)
    with pytest.raises(ConfigurationError, match="--fusion-tier"):
        agent.prepare("test", "fusion", fusion_tier=FusionTier.HIGH)


@pytest.mark.parametrize("tier", list(FusionTier))
def test_allow_all_replaces_allowlist_and_passes_fusion_tier(repo, tier):
    class Runtime:
        def inspect(self):
            return "version", (
                "--prompt --allow-all --no-ask-user --disable-builtin-mcps "
                "--no-auto-update --secret-env-vars --stream --model --fusion-tier"
            )

    agent = CopilotAgent(Runtime(), copilot_agent_config(allowed_tools=""))
    _, args = agent.prepare("task", "fusion", allow_all=True, fusion_tier=tier)
    assert "--allow-all" in args
    assert "--model=fusion" in args and f"--fusion-tier={tier}" in args
    assert not any(arg.startswith("--allow-tool") for arg in args)


def test_workspace_conflicts_do_not_overwrite_project(repo, monkeypatch):
    settings = copilot_agent_config(enabled=True)
    runtime = DockerRuntime(repo, settings)
    runtime.docker_env = os.environ.copy()
    captured = []
    job_id = "a" * 32
    real_popen = subprocess.Popen

    def fake_popen(command, **kwargs):
        if command[0] == "docker":
            captured.append(command)
            return None
        return real_popen(command, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", fake_popen)
        runtime.start(job_id, ["--prompt=test"], "dummy-token", threading.Event())
    _, workspace, _ = runtime.workspaces[job_id]
    assert not (workspace / ".git").exists()
    assert str(repo) not in " ".join(captured[0])
    assert "dummy-token" not in " ".join(captured[0])
    (workspace / "README.md").write_text("agent change")
    (repo / "README.md").write_text("concurrent change")
    with pytest.raises(ConfigurationError, match="project changed during execution"):
        runtime.finish(job_id)
    assert (repo / "README.md").read_text() == "concurrent change"
    assert not workspace.exists()


def test_workspace_rejects_hardlinked_project_files(repo, tmp_path):
    path = repo / "linked.txt"
    original = tmp_path / "outside.txt"
    original.write_text("outside")
    try:
        os.link(original, path)
    except OSError:
        pytest.skip("hard links are unavailable")
    runtime = DockerRuntime(repo, copilot_agent_config(enabled=True))
    runtime.docker_env = os.environ.copy()
    with pytest.raises(ConfigurationError, match="hard-linked"):
        runtime.start("b" * 32, ["--prompt=test"], "dummy-token", threading.Event())
    assert original.read_text() == "outside"


def test_workspace_rejects_server_credentials(repo):
    (repo / "secret.txt").write_text("server-secret-value")
    runtime = DockerRuntime(repo, copilot_agent_config(enabled=True), forbidden_secrets=("server-secret-value",))
    runtime.docker_env = os.environ.copy()
    with pytest.raises(ConfigurationError, match="contains a server credential"):
        runtime.start("c" * 32, ["--prompt=test"], "dummy-token", threading.Event())


def test_workspace_scan_fails_on_unreadable_directory(repo, monkeypatch):
    runtime = DockerRuntime(repo, copilot_agent_config(enabled=True))

    def broken_walk(root, *, followlinks, onerror):
        onerror(PermissionError("unreadable directory"))
        return iter(())

    with monkeypatch.context() as patch:
        patch.setattr(os, "walk", broken_walk)
        with pytest.raises(PermissionError, match="unreadable directory"):
            runtime._files(repo)


def test_workspace_rejects_external_git_metadata(repo, tmp_path):
    worktree = tmp_path / "worktree"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-b", "agent-test", str(worktree)],
        check=True, capture_output=True,
    )
    runtime = DockerRuntime(worktree, copilot_agent_config(enabled=True))
    runtime.docker_env = os.environ.copy()
    with pytest.raises(ConfigurationError, match="Git metadata inside"):
        runtime.start("d" * 32, ["--prompt=test"], "dummy-token", threading.Event())


def test_remote_docker_daemon_is_rejected(repo, monkeypatch):
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_HOST", "tcp://example.test:2375")
    runtime = DockerRuntime(repo, copilot_agent_config(enabled=True))
    with pytest.raises(ConfigurationError, match="local Docker daemon"):
        runtime.inspect()


@pytest.mark.skipif(os.environ.get("RCA_DOCKER_TESTS") != "1", reason="requires built rca-copilot image")
def test_real_copilot_cli_dry_run(repo):
    service = make_service(repo)
    settings = copilot_agent_config(enabled=True)
    manager = JobManager(service, CopilotAgent(DockerRuntime(repo, settings), settings), settings, None)
    request = {"project": repo.name, "prompt": "not executed", "idempotency_key": "real-dry", "dry_run": True}
    with TestClient(create_app(service, TOKEN, jobs=manager)) as api:
        job_id = api.post("/api/v1/agents/copilot/execute", headers=AUTH, json=request).json()["id"]
        job = wait_job(api, job_id)
        assert job["status"] == "completed", job
        assert "GitHub Copilot CLI" in job["version"]


@pytest.mark.skipif(os.environ.get("RCA_DOCKER_TESTS") != "1", reason="requires Docker and node:22 image")
def test_real_docker_isolates_workspace_and_applies_only_git_visible_changes(repo, tmp_path):
    tag = "rca-test-" + os.urandom(8).hex()
    build = tmp_path / "docker"
    build.mkdir()
    (build / "Dockerfile").write_text(
        "FROM node:22\nCOPY copilot /usr/local/bin/copilot\nRUN chmod +x /usr/local/bin/copilot\n"
    )
    (build / "copilot").write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = --version ]; then echo fake-version; exit 0; fi\n"
        "if [ \"$1\" = --help ]; then echo '--prompt --allow-tool --trust-folder --no-ask-user "
        "--disable-builtin-mcps --no-auto-update --secret-env-vars --stream --model'; exit 0; fi\n"
        "test ! -e /workspace/.git || exit 21\n"
        "if (echo bad > /etc/rca-test) 2>/dev/null; then exit 22; fi\n"
        "echo updated > README.md\n"
        "echo ignored > ignored.log\n"
        "echo \"$COPILOT_GITHUB_TOKEN\"\n",
        newline="\n",
    )
    subprocess.run(["docker", "build", "-t", tag, str(build)], check=True, capture_output=True)
    try:
        (repo / ".gitignore").write_text("*.log\n")
        service = make_service(repo)
        settings = copilot_agent_config(enabled=True, image=tag)
        runtime = DockerRuntime(repo, settings)
        manager = JobManager(service, CopilotAgent(runtime, settings), settings, "dummy-token")
        request = {"project": repo.name, "prompt": "test", "idempotency_key": "docker"}
        with TestClient(create_app(service, TOKEN, jobs=manager)) as api:
            job_id = api.post("/api/v1/agents/copilot/execute", headers=AUTH, json=request).json()["id"]
            job = wait_job(api, job_id)
            assert job["status"] == "completed", job
            assert (repo / "README.md").read_text().strip() == "updated"
            assert not (repo / "ignored.log").exists()
            logs = api.get(f"/api/v1/jobs/{job_id}/logs", headers=AUTH).json()["lines"]
            assert "dummy-token" not in "".join(logs)
    finally:
        subprocess.run(["docker", "image", "rm", tag], check=True, capture_output=True)
