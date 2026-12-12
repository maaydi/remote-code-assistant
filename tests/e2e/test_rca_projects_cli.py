"""R5 (3.4) through the real CLI against a live server that exposes two projects."""

import json
import tomllib

import pytest
from conftest import TOKEN, FakeAgent, copilot_agent_config, make_repo_pair, make_service, tree_snapshot, write
from fastapi.testclient import TestClient
from test_rca_cli import runner, serving

from remote_code_assistant.cli.main import app
from remote_code_assistant.config import load_settings
from remote_code_assistant.server.api import create_app
from remote_code_assistant.server.projects import ProjectRegistry, ProjectRuntime


@pytest.fixture
def two_projects(tmp_path):
    """``({name: (server clone, local clone)}, url)`` for a live server with projects alpha and beta."""
    pairs = {name: make_repo_pair(tmp_path, name) for name in ("alpha", "beta")}
    registry = ProjectRegistry(
        [ProjectRuntime(name, make_service(remote), None, copilot_agent_config()) for name, (remote, _) in pairs.items()]
    )
    with serving(create_app(registry, TOKEN)) as url:
        yield pairs, url


def options(local, url):
    return ["--server", url, "--project", str(local), "--token", TOKEN]


def test_several_projects_and_no_choice_is_a_usage_error_that_says_how_to_choose(two_projects):
    pairs, url = two_projects
    result = runner.invoke(app, [*options(pairs["alpha"][1], url), "status"])
    assert result.exit_code == 2, result.output
    assert "exposes 2 projects (alpha, beta)" in result.output
    assert "--use NAME" in result.output and "[projects.alpha]" in result.output


def test_use_picks_the_project_and_each_one_sees_only_its_own_changes(two_projects):
    pairs, url = two_projects
    write(pairs["alpha"][0], "only-alpha.txt", "a\n")
    write(pairs["beta"][0], "only-beta.txt", "b\n")
    alpha = runner.invoke(app, [*options(pairs["alpha"][1], url), "--use", "alpha", "status"])
    beta = runner.invoke(app, [*options(pairs["beta"][1], url), "--use", "beta", "status"])
    assert alpha.exit_code == beta.exit_code == 0, (alpha.output, beta.output)
    assert "only-alpha.txt" in alpha.output and "only-beta.txt" not in alpha.output
    assert "only-beta.txt" in beta.output and "only-alpha.txt" not in beta.output


def test_use_with_an_unknown_project_is_a_usage_error(two_projects):
    pairs, url = two_projects
    result = runner.invoke(app, [*options(pairs["alpha"][1], url), "--use", "gamma", "status"])
    assert result.exit_code == 2, result.output
    assert "unknown project 'gamma'" in result.output and "alpha, beta" in result.output


def test_the_environment_can_choose_the_project(two_projects, monkeypatch):
    pairs, url = two_projects
    monkeypatch.setenv("RCA_CLIENT_USE", "beta")
    result = runner.invoke(app, [*options(pairs["beta"][1], url), "projects"])
    assert result.exit_code == 0, result.output
    assert "(in use)" in result.output and "beta" in result.output


def test_a_clone_mapped_in_the_configuration_needs_no_use_and_pulls_into_that_clone(two_projects, tmp_path):
    pairs, url = two_projects
    write(pairs["beta"][0], "from-beta.txt", "b\n")
    config = tmp_path / "rca.toml"
    config.write_text(
        f'[client]\nserver_url = "{url}"\n\n'
        + "".join(f'[projects.{name}]\nlocal_path = "{local.as_posix()}"\n\n' for name, (_, local) in pairs.items())
    )
    base = ["--config", str(config), "--token", TOKEN]
    pull = runner.invoke(app, [*base, "--project", str(pairs["beta"][1]), "pull", "--yes"])
    assert pull.exit_code == 0, pull.output
    assert tree_snapshot(pairs["beta"][1]) == tree_snapshot(pairs["beta"][0])
    assert not (pairs["alpha"][1] / "from-beta.txt").exists()


def test_the_shell_switches_projects_and_refuses_one_without_a_mapping(two_projects, monkeypatch, tmp_path):
    pairs, url = two_projects
    write(pairs["alpha"][0], "from-alpha.txt", "a\n")
    config = tmp_path / "rca.toml"
    config.write_text(
        f'[client]\nserver_url = "{url}"\nuse = "beta"\n\n[projects.beta]\nlocal_path = "{pairs["beta"][1].as_posix()}"\n'
    )
    base = ["--config", str(config), "--token", TOKEN, "--project", str(pairs["beta"][1])]
    refused = runner.invoke(app, base, input="/projects\n/use alpha\n/exit\n")
    assert "alpha" in refused.output and "(no local mapping)" in refused.output
    assert "no local mapping for project 'alpha'" in refused.output
    assert "beta >" in refused.output and "alpha >" not in refused.output
    assert not (pairs["beta"][1] / "from-alpha.txt").exists()


def test_doctor_json_names_the_project_it_works_on_and_fails_without_a_choice(two_projects):
    pairs, url = two_projects
    chosen = runner.invoke(app, [*options(pairs["alpha"][1], url), "--use", "alpha", "doctor", "--json"])
    assert chosen.exit_code == 0, chosen.output
    checks = {c["id"]: c for c in json.loads(chosen.stdout)["checks"]}
    assert checks["project"]["status"] == "ok" and checks["project"]["detail"].startswith("alpha")
    assert checks["remote_tree"]["status"] == "ok"

    unchosen = runner.invoke(app, [*options(pairs["alpha"][1], url), "doctor", "--json"])
    assert unchosen.exit_code == 1, unchosen.output
    checks = {c["id"]: c for c in json.loads(unchosen.stdout)["checks"]}
    assert checks["project"]["status"] == "fail" and "--use" in checks["project"]["hint"]
    assert checks["agent"]["status"] == checks["remote_tree"]["status"] == "skip"


def test_init_with_several_projects_maps_this_clone_and_stores_no_use(two_projects, monkeypatch, tmp_path):
    pairs, url = two_projects
    monkeypatch.chdir(pairs["beta"][1])
    target = tmp_path / "written.toml"
    result = runner.invoke(
        app,
        [
            "--use",
            "beta",
            "init",
            "--path",
            str(target),
            "--server-url",
            url,
            "--token",
            TOKEN,
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Mapped project 'beta' to this clone" in result.output
    written = tomllib.loads(target.read_text())
    assert "use" not in written["client"]
    assert written["projects"]["beta"]["local_path"].replace("\\", "/") == pairs["beta"][1].as_posix()
    assert "alpha" not in written["projects"]
    monkeypatch.setenv("RCA_TOKEN", TOKEN)
    # the written file is enough: the clone says which project this is
    again = runner.invoke(app, ["--config", str(target), "--project", str(pairs["beta"][1]), "status"])
    assert again.exit_code == 0, again.output
    assert load_settings(target).projects["beta"].local_path is not None


def test_server_startup_routes_cli_agent_selection_in_multiple_projects(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from remote_code_assistant.server.agents import _FACTORIES

    pairs = {name: make_repo_pair(tmp_path, name) for name in ("alpha", "beta")}
    config = tmp_path / "server.toml"
    config.write_text(
        f'[security]\ntoken = "{TOKEN}"\n'
        + "".join(f'[projects.{name}]\npath = "{remote.as_posix()}"\n' for name, (remote, _) in pairs.items())
        + '[agents.copilot]\nruntime = "docker"\n'
        + '[agents.claude]\nruntime = "docker"\nexecutable = "claude"\ntimeout = 30\nmax_timeout = 60\n'
        + "[agents.gemini]\nenabled = false\n"
    )
    adapters = []
    executions = []

    def runtime(root, settings, **kwargs):
        executions.append((root, settings.executable, settings.timeout))
        return SimpleNamespace(root=root)

    def factory(runtime, settings):
        agent = FakeAgent(runtime.root)
        adapters.append(agent)
        return agent

    monkeypatch.setitem(_FACTORIES, "copilot", factory)
    monkeypatch.setitem(_FACTORIES, "claude", factory)
    monkeypatch.setattr("remote_code_assistant.server.cli.create_runtime", runtime)

    def run_server(api, **kwargs):
        with TestClient(api) as client:
            headers = {"Authorization": f"Bearer {TOKEN}"}
            response = client.get("/api/v1/agents/available", params={"project": "beta"}, headers=headers)
            assert response.json() == ["copilot", "claude"]
            assert all(agent.calls == 0 for agent in adapters)
        with serving(api) as url:
            local = pairs["beta"][1]
            result = runner.invoke(
                app,
                [
                    *options(local, url),
                    "--use",
                    "beta",
                    "run",
                    "task",
                    "--agent",
                    "claude",
                    "--dry-run",
                    "--poll",
                ],
            )
            assert result.exit_code == 0, result.output
            assert "agent=claude" in result.output and "completed" in result.output
            registry = api.state.registry
            assert registry.resolve("alpha").jobs.list() == []
            [job] = registry.resolve("beta").jobs.list()
            assert job.agent == "claude" and job.status == "completed"

    monkeypatch.setattr("remote_code_assistant.server.startup.uvicorn.run", run_server)
    result = runner.invoke(app, ["--config", str(config), "server"])
    assert result.exit_code == 0, result.output
    assert len(executions) == 4
    assert [(executable, timeout) for _, executable, timeout in executions] == [
        ("copilot", 1800),
        ("claude", 30),
        ("copilot", 1800),
        ("claude", 30),
    ]


def test_server_rejects_an_enabled_provider_without_an_adapter(repo, tmp_path, monkeypatch):
    config = tmp_path / "unknown.toml"
    config.write_text(f'[security]\ntoken = "{TOKEN}"\n[agents.unknown]\nruntime = "host"\n')
    monkeypatch.setattr("remote_code_assistant.server.cli.create_runtime", lambda *args, **kwargs: object())
    result = runner.invoke(app, ["--config", str(config), "server", "--project", str(repo)])
    assert result.exit_code == 2, result.output
    # The configuration is rejected before startup: a host-runtime agent requires
    # at least one docker-runtime agent to serve jobs (host edits in place, no isolation).
    assert "unknown requires at least one docker-runtime agent" in result.output
