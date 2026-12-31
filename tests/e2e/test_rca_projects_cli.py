"""5.0 through the real CLI: a live server serving every repository in its projects root."""

import json
import tomllib
from types import SimpleNamespace

import pytest
from conftest import TOKEN, FakeAgent, copilot_agent_config, init_repo, make_repo_pair, make_service, write
from fastapi.testclient import TestClient
from test_rca_cli import runner, serving

from remote_code_assistant.cli.main import app
from remote_code_assistant.config import load_settings
from remote_code_assistant.server.api import create_app
from remote_code_assistant.server.projects import FolderProjects, ProjectRuntime


@pytest.fixture
def two_projects(tmp_path):
    """``(pairs, url, server_root, client_root)``: alpha and beta, served from ``tmp/producer``."""
    pairs = {name: make_repo_pair(tmp_path, name) for name in ("alpha", "beta")}
    server_root, client_root = tmp_path / "producer", tmp_path / "consumer"
    catalog = FolderProjects(
        server_root, lambda spec: ProjectRuntime(spec.name, make_service(spec.root), None, copilot_agent_config()),
    )
    with serving(create_app(catalog, TOKEN)) as url:
        yield pairs, url, server_root, client_root


def base(url):
    return ["--server", url, "--token", TOKEN]


def test_a_command_runs_on_the_project_of_the_current_folder(two_projects, monkeypatch):
    pairs, url, _, _ = two_projects
    write(pairs["alpha"][0], "only-alpha.txt", "a\n")
    write(pairs["beta"][0], "only-beta.txt", "b\n")
    monkeypatch.chdir(pairs["alpha"][1] / "src")
    alpha = runner.invoke(app, [*base(url), "status"])
    monkeypatch.chdir(pairs["beta"][1])
    beta = runner.invoke(app, [*base(url), "status"])
    assert alpha.exit_code == beta.exit_code == 0, (alpha.output, beta.output)
    assert "only-alpha.txt" in alpha.output and "only-beta.txt" not in alpha.output
    assert "only-beta.txt" in beta.output and "only-alpha.txt" not in beta.output


def test_outside_any_project_folder_a_command_says_how_to_choose(two_projects, monkeypatch):
    _, url, _, client_root = two_projects
    monkeypatch.chdir(client_root)
    result = runner.invoke(app, [*base(url), "status"])
    assert result.exit_code == 2, result.output
    assert "run this command from inside a project's clone" in result.output and "/use NAME" in result.output


def test_a_folder_the_server_does_not_have_is_named(two_projects, monkeypatch):
    _, url, _, client_root = two_projects
    init_repo(client_root / "local-only")
    monkeypatch.chdir(client_root / "local-only")
    result = runner.invoke(app, [*base(url), "pull", "--yes"])
    assert result.exit_code == 2, result.output
    assert 'no project with name "local-only" on the server' in result.output


def test_ls_lists_the_servers_projects_including_a_fresh_clone(two_projects, monkeypatch):
    pairs, url, server_root, client_root = two_projects
    write(init_repo(server_root / "gamma"), "README.md", "g\n")
    monkeypatch.chdir(pairs["beta"][1])
    result = runner.invoke(app, [*base(url), "ls"])
    assert result.exit_code == 0, result.output
    assert "* beta" in result.output and "  alpha" in result.output
    assert "gamma" in result.output and "(no local clone yet:" in result.output


def test_removed_options_and_commands_fail(two_projects, monkeypatch):
    pairs, url, _, _ = two_projects
    monkeypatch.chdir(pairs["alpha"][1])
    for args in (["--use", "beta", "status"], ["--project", "beta", "status"], ["use", "beta"], ["projects"]):
        result = runner.invoke(app, [*base(url), *args])
        assert result.exit_code == 2, (args, result.output)


def test_the_shell_switches_projects_with_use_and_pulls_into_the_right_clone(two_projects, monkeypatch):
    pairs, url, _, client_root = two_projects
    write(pairs["alpha"][0], "from-alpha.txt", "a\n")
    write(pairs["beta"][0], "from-beta.txt", "b\n")
    monkeypatch.chdir(client_root)
    # Interactive: a failing command (no project yet, an unknown name) reports and the session goes on.
    monkeypatch.setattr("remote_code_assistant.client.shell._is_interactive", lambda: True)
    session = runner.invoke(
        app, base(url),
        input="/status\n/use undefined\n/use alpha\n/use beta\n/pull --yes\n/use -\n/pull --yes\n/use\n/exit\n",
    )
    assert session.exit_code == 0, session.output
    assert "~ >" in session.output and "beta >" in session.output and "alpha >" in session.output
    assert "no project selected" in session.output
    assert 'no project with name "undefined" on the server' in session.output
    assert (pairs["beta"][1] / "from-beta.txt").read_text() == "b\n"
    assert (pairs["alpha"][1] / "from-alpha.txt").read_text() == "a\n"
    assert not (pairs["beta"][1] / "from-alpha.txt").exists()
    assert not (pairs["alpha"][1] / "from-beta.txt").exists()


def test_doctor_json_names_the_project_of_the_current_folder_and_warns_outside_one(two_projects, monkeypatch):
    pairs, url, _, client_root = two_projects
    monkeypatch.chdir(pairs["alpha"][1])
    chosen = runner.invoke(app, [*base(url), "doctor", "--json"])
    assert chosen.exit_code == 0, chosen.output
    checks = {c["id"]: c for c in json.loads(chosen.stdout)["checks"]}
    assert checks["project"]["status"] == "ok" and checks["project"]["detail"].startswith("alpha")
    assert checks["remote_tree"]["status"] == "ok" and checks["projects_root"]["status"] == "ok"

    monkeypatch.chdir(client_root)
    unchosen = runner.invoke(app, [*base(url), "doctor", "--json"])
    assert unchosen.exit_code == 0, unchosen.output  # a warning, not a failure
    checks = {c["id"]: c for c in json.loads(unchosen.stdout)["checks"]}
    assert checks["project"]["status"] == "warn" and "/use NAME" in checks["project"]["hint"]
    assert checks["agent"]["status"] == checks["remote_tree"]["status"] == "skip"


def test_client_init_writes_the_projects_root_and_nothing_per_project(two_projects, monkeypatch, tmp_path):
    pairs, url, _, client_root = two_projects
    monkeypatch.chdir(pairs["beta"][1])
    target = tmp_path / "written.toml"
    result = runner.invoke(app, ["init", "--path", str(target), "--server-url", url, "--token", TOKEN])
    assert result.exit_code == 0, result.output
    assert "Server projects: alpha, beta" in result.output and "Cloned here: alpha, beta" in result.output
    written = tomllib.loads(target.read_text())
    assert "projects" not in written and "use" not in written["client"] and "project" not in written["client"]
    assert load_settings(target).client.projects_root.resolve() == client_root.resolve()
    monkeypatch.setenv("RCA_TOKEN", TOKEN)
    again = runner.invoke(app, ["--config", str(target), "status"])  # the folder says which project this is
    assert again.exit_code == 0, again.output


def test_server_serves_its_projects_root_and_routes_agent_selection(tmp_path, monkeypatch):
    from remote_code_assistant.server.agents import _FACTORIES

    pairs = {name: make_repo_pair(tmp_path, name) for name in ("alpha", "beta")}
    server_root = tmp_path / "producer"
    config = tmp_path / "server.toml"
    config.write_text(
        f'[security]\ntoken = "{TOKEN}"\n[server]\nprojects_root = "{server_root.as_posix()}"\n'
        + '[agents.copilot]\nruntime = "docker"\n'
        + '[agents.claude]\nruntime = "docker"\nexecutable = "claude"\ntimeout = 30\nmax_timeout = 60\n'
        + "[agents.gemini]\nenabled = false\n"
    )
    adapters, executions = [], []

    def runtime(root, settings, **kwargs):
        executions.append((root, settings.executable, settings.timeout))
        return SimpleNamespace(root=root)

    def factory(runtime, settings):
        agent = FakeAgent(runtime.root)
        adapters.append(agent)
        return agent

    monkeypatch.setitem(_FACTORIES, "copilot", factory)
    monkeypatch.setitem(_FACTORIES, "claude", factory)
    monkeypatch.setattr("remote_code_assistant.server.factory.create_runtime", runtime)

    def run_server(api, **kwargs):
        with TestClient(api) as client:
            headers = {"Authorization": f"Bearer {TOKEN}"}
            assert client.get("/api/v1/projects", headers=headers).json() == {"projects": ["alpha", "beta"]}
            assert executions == []  # nothing is built before a project is used
            response = client.get("/api/v1/agents/available", params={"project": "beta"}, headers=headers)
            assert response.json() == ["copilot", "claude"]
            assert all(agent.calls == 0 for agent in adapters)
        with serving(api) as url:
            monkeypatch.chdir(pairs["beta"][1])
            result = runner.invoke(app, [*base(url), "run", "task", "--agent", "claude", "--dry-run", "--poll"])
            assert result.exit_code == 0, result.output
            assert "agent=claude" in result.output and "completed" in result.output
            registry = api.state.registry
            [job] = registry.resolve("beta").jobs.list()
            assert job.agent == "claude" and job.status == "completed"
            assert registry.resolve("alpha").jobs.list() == []

    monkeypatch.setattr("remote_code_assistant.server.startup.uvicorn.run", run_server)
    result = runner.invoke(app, ["--config", str(config), "server"])
    assert result.exit_code == 0, result.output
    assert "serving projects from" in result.output and "2 found: alpha, beta" in result.output
    assert [(executable, timeout) for _, executable, timeout in executions] == [
        ("copilot", 1800), ("claude", 30), ("copilot", 1800), ("claude", 30),
    ]


def test_server_needs_a_projects_root(tmp_path):
    config = tmp_path / "server.toml"
    config.write_text(f'[security]\ntoken = "{TOKEN}"\n')
    result = runner.invoke(app, ["--config", str(config), "server"])
    assert result.exit_code == 2, result.output
    assert "no projects root configured" in result.output


def test_server_rejects_an_old_configuration_with_instructions(tmp_path):
    config = tmp_path / "server.toml"
    config.write_text(f'[security]\ntoken = "{TOKEN}"\n[server]\nproject = "/srv/my-app"\n')
    result = runner.invoke(app, ["--config", str(config), "server"])
    assert result.exit_code == 2, result.output
    assert "[server].project was removed in 5.0" in result.output


def test_server_rejects_an_enabled_provider_without_an_adapter(repo, tmp_path, monkeypatch):
    config = tmp_path / "unknown.toml"
    config.write_text(f'[security]\ntoken = "{TOKEN}"\n[agents.unknown]\nruntime = "host"\n')
    monkeypatch.setattr("remote_code_assistant.server.factory.create_runtime", lambda *args, **kwargs: object())
    result = runner.invoke(app, ["--config", str(config), "server", "--projects-root", str(repo.parent)])
    assert result.exit_code == 2, result.output
    # The configuration is rejected before startup: a host-runtime agent requires
    # at least one docker-runtime agent to serve jobs (host edits in place, no isolation).
    assert "unknown requires at least one docker-runtime agent" in result.output


def test_server_rejects_an_unregistered_provider_at_startup_not_on_first_use(repo, tmp_path, monkeypatch):
    config = tmp_path / "unregistered.toml"
    config.write_text(f'[security]\ntoken = "{TOKEN}"\n[agents.mystery]\nruntime = "docker"\n')
    monkeypatch.setattr("remote_code_assistant.server.startup.uvicorn.run", lambda *a, **k: pytest.fail("started"))
    result = runner.invoke(app, ["--config", str(config), "server", "--projects-root", str(repo.parent)])
    assert result.exit_code == 2, result.output
    assert "Unknown agent type: mystery" in result.output


def test_server_supports_builtin_claude_via_enabled_agents_without_monkeypatching(tmp_path, monkeypatch):
    root = tmp_path / "srv"
    pairs = {name: make_repo_pair(tmp_path, name) for name in ("alpha",)}
    (root / "alpha").parent.mkdir(parents=True, exist_ok=True)
    pairs["alpha"][0].rename(root / "alpha")
    config = tmp_path / "server.toml"
    config.write_text(
        f'[server]\nprojects_root = "{root.as_posix()}"\n'
        f'[security]\ntoken = "{TOKEN}"\n'
        '[execution]\ndefault_agent = "claude"\nenabled_agents = "copilot,claude"\n',
        encoding="utf-8",
    )

    class StubRuntime:
        requires_token = True

        def inspect(self):
            return (
                "2.1.334 (Claude Code)",
                "--print --no-session-persistence --permission-prompts --allowedTools --dangerously-skip-permissions",
            )

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-e2e-test")
    monkeypatch.setattr("remote_code_assistant.server.factory.create_runtime", lambda *args, **kwargs: StubRuntime())

    def run_server(api, **kwargs):
        with TestClient(api) as client:
            headers = {"Authorization": f"Bearer {TOKEN}"}
            caps = client.get("/api/v1/capabilities", params={"project": "alpha"}, headers=headers).json()
            assert caps["default_agent"] == "claude"
            by_name = {item["name"]: item for item in caps["agents"]}
            assert by_name["claude"]["available"] is True and by_name["claude"]["version"] == "2.1.334"
        with serving(api) as url:
            monkeypatch.chdir(pairs["alpha"][1])
            result = runner.invoke(app, [*base(url), "run", "task", "--dry-run", "--poll"])
            assert result.exit_code == 0, result.output
            assert "agent=claude" in result.output and "completed" in result.output

    monkeypatch.setattr("remote_code_assistant.server.startup.uvicorn.run", run_server)
    result = runner.invoke(app, ["--config", str(config), "server"])
    assert result.exit_code == 0, result.output
