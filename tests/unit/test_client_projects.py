"""5.0, client side: the projects root, the project of the current folder, /ls, /use, and doctor."""

import json
import sys
from contextlib import suppress

import httpx
import pytest
from conftest import TOKEN, commit_all, copilot_agent_config, init_repo, make_repo_pair, make_service, write
from fastapi.testclient import TestClient

from remote_code_assistant.client.doctor import run_checks
from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.client.projects import (
    check_local_clone,
    default_projects_root,
    folder_name,
    project_from_folder,
    projects_root,
)
from remote_code_assistant.client.shell import open_context
from remote_code_assistant.config import Settings
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.models import ClientMetadata
from remote_code_assistant.server.api import create_app
from remote_code_assistant.server.projects import FolderProjects, ProjectRuntime


@pytest.fixture
def world(tmp_path):
    """``(pairs, app, server_root, client_root)``: alpha and beta cloned on both sides, gamma on the server only."""
    pairs = {name: make_repo_pair(tmp_path, name) for name in ("alpha", "beta")}
    server_root, client_root = tmp_path / "producer", tmp_path / "consumer"
    gamma = init_repo(server_root / "gamma")  # on the server only: no local clone
    write(gamma, "README.md", "gamma\n")
    commit_all(gamma, "initial")
    catalog = FolderProjects(
        server_root, lambda spec: ProjectRuntime(spec.name, make_service(spec.root), None, copilot_agent_config()),
    )
    return pairs, create_app(catalog, TOKEN), server_root, client_root


def settings_for(root=None):
    client = {"server_url": "http://localhost"}
    if root is not None:
        client["projects_root"] = str(root)
    return Settings.model_validate({"client": client})


@pytest.fixture
def session(world, monkeypatch):
    """``open_session(settings, here)``: a context manager like ``open_context``, started in folder ``here``."""
    _, app, _, _ = world

    def open_session(settings, here, *, interactive=True):
        monkeypatch.chdir(here)
        connection = HttpClient("http://testserver", TOKEN, metadata=ClientMetadata(), http_client=TestClient(app))
        monkeypatch.setattr("remote_code_assistant.client.shell.HttpClient", lambda *a, **k: connection)
        return open_context(settings, session=interactive)

    return open_session


def run_line(context, line):
    context.registry.dispatch(line, context)


# ---------------------------------------------------------------- the projects root
def test_the_default_projects_root_is_the_parent_of_the_clone_you_are_in(world, tmp_path):
    pairs, _, _, client_root = world
    assert default_projects_root(pairs["alpha"][1] / "src") == client_root.resolve()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    assert default_projects_root(elsewhere) == elsewhere.resolve()


def test_a_configured_projects_root_wins(world, tmp_path):
    pairs, _, _, client_root = world
    assert projects_root(settings_for(tmp_path / "mine"), pairs["alpha"][1]) == (tmp_path / "mine").resolve()
    assert projects_root(settings_for(), pairs["alpha"][1]) == client_root.resolve()


def test_the_project_is_the_first_folder_below_the_root(world):
    pairs, _, _, root = world
    available = ["alpha", "beta"]
    assert project_from_folder(root, pairs["alpha"][1], available) == "alpha"
    assert project_from_folder(root, pairs["alpha"][1] / "src" / "services", available) == "alpha"
    assert project_from_folder(root, root, available) is None
    assert project_from_folder(root, root.parent, available) is None
    assert project_from_folder(root, root / "gamma", available) is None  # not offered by the server
    assert folder_name(root, root / "gamma" / "x") == "gamma"


@pytest.mark.skipif(sys.platform != "win32", reason="case-insensitive paths are a Windows matter")
def test_on_windows_the_folder_may_be_spelled_in_another_case(world):
    pairs, _, _, root = world
    assert project_from_folder(root, root / "ALPHA", ["alpha", "beta"]) == "alpha"


def test_a_local_clone_must_exist_and_be_a_git_working_tree_of_its_own(world, tmp_path):
    pairs, _, _, root = world
    assert check_local_clone(pairs["alpha"][1], "alpha") == pairs["alpha"][1]
    with pytest.raises(ConfigurationError, match=r"project 'gamma' has no local clone yet: expected it at"):
        check_local_clone(tmp_path / "nowhere" / "gamma", "gamma")
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(ConfigurationError, match="is not a Git working tree"):
        check_local_clone(plain, "plain")
    with pytest.raises(ConfigurationError, match="not a Git working tree of its own"):
        check_local_clone(pairs["alpha"][1] / "src", "src")


def test_the_clone_need_not_share_history_with_the_server(world, tmp_path):
    unrelated = init_repo(tmp_path / "unrelated" / "alpha")  # a repository with no commit in common: fine
    assert check_local_clone(unrelated, "alpha") == unrelated


# ---------------------------------------------------------------- starting a session
def test_the_session_starts_on_the_project_of_the_current_folder(world, session):
    pairs, _, _, root = world
    with session(settings_for(), pairs["beta"][1] / "src") as context:
        assert context.project == "beta"
        assert context.projects_root == root.resolve()
        assert context.local_project == root.resolve() / "beta"
        assert context.projects == ["alpha", "beta", "gamma"]


def test_outside_any_project_the_session_starts_with_none(world, session, capsys):
    _, _, _, root = world
    with session(settings_for(root), root) as context:
        assert context.project is None and context.local_project is None
        with pytest.raises(ConfigurationError, match="no project selected; /ls lists the server's projects"):
            run_line(context, "/status")
        run_line(context, "/use")
    assert "no project selected" in capsys.readouterr().out


def test_a_single_command_outside_any_project_says_how_to_choose(world, session):
    _, _, _, root = world
    with session(settings_for(root), root, interactive=False) as context:
        with pytest.raises(ConfigurationError, match=r"run this command from inside a project's clone"):
            run_line(context, "/jobs")


def test_a_folder_the_server_does_not_have_is_named_in_the_error(world, session, tmp_path):
    _, _, _, root = world
    init_repo(root / "local-only")
    with session(settings_for(), root / "local-only", interactive=False) as context:
        assert context.project is None
        with pytest.raises(ConfigurationError, match='no project with name "local-only" on the server'):
            run_line(context, "/status")


# ---------------------------------------------------------------- /ls and /use
def test_ls_lists_the_servers_projects_with_their_clones_and_marks_the_current_one(world, session, capsys):
    pairs, _, server_root, root = world
    with session(settings_for(), pairs["alpha"][1]) as context:
        init_repo(server_root / "delta")  # cloned on the server while the session runs
        run_line(context, "/ls")
        assert context.projects == ["alpha", "beta", "delta", "gamma"]
    lines = capsys.readouterr().out.splitlines()
    alpha = next(line for line in lines if " alpha " in f"{line} ")
    assert alpha.startswith("* ") and str(root.resolve() / "alpha") in alpha
    gamma = next(line for line in lines if "gamma" in line)
    assert gamma.startswith("  ") and "(no local clone yet:" in gamma
    assert any("delta" in line for line in lines)


def test_use_switches_project_and_clone_together_and_goes_back(world, session, capsys):
    pairs, _, _, root = world
    with session(settings_for(), pairs["alpha"][1]) as context:
        context.capabilities = object()  # anything remembered about alpha ...
        run_line(context, "/use beta")
        assert context.project == "beta" and context.local_project == root.resolve() / "beta"
        assert context.capabilities is None  # ... is forgotten
        run_line(context, "/use -")
        assert context.project == "alpha"
        run_line(context, "/use -")
        assert context.project == "beta"
        run_line(context, "/use")
    out = capsys.readouterr().out
    assert f"using beta  ->  {root.resolve() / 'beta'}" in out
    assert out.rstrip().endswith(f"beta  ->  {root.resolve() / 'beta'}")


def test_use_with_an_unknown_name_says_so_and_keeps_the_current_project(world, session):
    pairs, _, _, _ = world
    with session(settings_for(), pairs["alpha"][1]) as context:
        with pytest.raises(ConfigurationError, match='^no project with name "undefined" on the server$'):
            run_line(context, "/use undefined")
        assert context.project == "alpha" and context.previous_project is None
        with pytest.raises(ConfigurationError, match="no previous project"):
            run_line(context, "/use -")


def test_use_of_a_project_without_a_clone_warns_and_only_local_commands_refuse(world, session, capsys):
    pairs, _, _, root = world
    with session(settings_for(), pairs["alpha"][1]) as context:
        run_line(context, "/use gamma")
        assert context.project == "gamma"
        assert "has no local clone yet" in capsys.readouterr().err
        for line in ("/pull --yes", "/diff", "/status", "/undo --yes"):
            with pytest.raises(ConfigurationError, match="project 'gamma' has no local clone yet"):
                run_line(context, line)
        run_line(context, "/info")  # remote-only commands work
    assert "gamma  ->" in capsys.readouterr().out


def test_info_shows_the_projects_root_and_the_others(world, session, capsys):
    pairs, _, _, root = world
    with session(settings_for(), pairs["beta"][1]) as context:
        run_line(context, "/info")
    out = capsys.readouterr().out
    assert str(root.resolve()) in out and "Others" in out and "alpha, gamma" in out


def test_a_pull_applies_to_the_clone_of_the_project_in_use(world, session):
    pairs, _, _, _ = world
    write(pairs["alpha"][0], "from-alpha.txt", "alpha content\n")
    write(pairs["beta"][0], "from-beta.txt", "beta content\n")
    with session(settings_for(), pairs["alpha"][1]) as context:
        run_line(context, "/pull --yes")
        assert (pairs["alpha"][1] / "from-alpha.txt").read_text() == "alpha content\n"
        assert not (pairs["alpha"][1] / "from-beta.txt").exists()
        run_line(context, "/use beta")
        run_line(context, "/pull --yes")
    assert (pairs["beta"][1] / "from-beta.txt").read_text() == "beta content\n"
    assert not (pairs["beta"][1] / "from-alpha.txt").exists()


# ---------------------------------------------------------------- what is sent
class Recorder:
    def __init__(self):
        self.requests = []

    def handle(self, request):
        self.requests.append((request.method, request.url.raw_path.decode(), dict(request.url.params)))
        return httpx.Response(404, json={"detail": "nothing here"})

    def client(self, project):
        return HttpClient(
            "http://testserver", "t", metadata=ClientMetadata(project=project),
            http_client=httpx.Client(transport=httpx.MockTransport(self.handle), base_url="http://testserver"),
        )


def test_every_project_scoped_call_names_the_project_and_the_global_ones_do_not():
    recorder = Recorder()
    client = recorder.client("alpha")
    calls = (
        client.status, client.detailed_status, client.create_change_set, client.jobs, client.capabilities,
        lambda: client.get_change_set("c"), lambda: client.change_diff("c"), lambda: client.change_diff("c", "src"),
        lambda: client.job("j"), lambda: client.job_logs("j", 0), lambda: client.job_changes("j"),
        lambda: client.cancel_job("j"), client.health, client.projects, lambda: client.project("beta"),
    )
    for call in calls:
        with suppress(Exception):  # every answer is a 404; only what was asked matters here
            call()
    with suppress(Exception):  # the stream also fails with the 404
        list(client.stream_job("j", 3))
    unscoped = ("/health", "/api/v1/projects", "/api/v1/projects/beta")
    scoped = [(path, params) for _, path, params in recorder.requests if path.split("?")[0] not in unscoped]
    assert scoped and all(params.get("project") == "alpha" for _, params in scoped), scoped
    assert [params for _, path, params in recorder.requests if path.split("?")[0] in unscoped] == [{}, {}, {}]
    assert any("/stream" in path for path, _ in scoped)


def test_project_names_are_url_quoted_and_listing_can_ask_for_a_rescan():
    recorder = Recorder()
    client = recorder.client(None)
    with suppress(Exception):
        client.project("a/../b")
    with suppress(Exception):
        client.projects(refresh=True)
    assert recorder.requests[0][1] == "/api/v1/projects/a%2F..%2Fb"
    assert recorder.requests[1][2] == {"refresh": "true"}


def test_without_a_selected_project_nothing_extra_is_sent():
    recorder = Recorder()
    client = recorder.client(None)
    for call in (client.status, client.jobs, lambda: client.change_diff("c")):
        with suppress(Exception):
            call()
    assert [params for _, _, params in recorder.requests] == [{"include_untracked": "true"}, {}, {}]


# ---------------------------------------------------------------- /doctor
def diagnose(app, root, here=None, *, project=None):
    metadata = ClientMetadata(project=project)
    with HttpClient("http://testserver", TOKEN, metadata=metadata, http_client=TestClient(app)) as client:
        return {c.id: c for c in run_checks(
            client=client, server_url="http://127.0.0.1:8765", verify_tls=True, projects_root=root, here=here,
        ).checks}


def test_doctor_takes_the_project_of_the_current_folder(world):
    pairs, app, _, root = world
    checks = diagnose(app, root, pairs["beta"][1])
    assert checks["project"].status == "ok" and checks["project"].detail.startswith("beta ->")
    assert checks["projects_root"].status == "ok" and "2 of the server's 3 projects" in checks["projects_root"].detail
    assert checks["local_repo"].status == "ok" and "beta" in checks["local_repo"].detail
    assert checks["remote_tree"].status == "ok" and "clean" in checks["remote_tree"].detail


def test_doctor_in_a_session_checks_the_project_the_session_selected(world):
    pairs, app, _, root = world
    checks = diagnose(app, root, None, project="alpha")
    assert checks["project"].detail.startswith("alpha ->") and "alpha" in checks["local_repo"].detail


def test_doctor_without_a_project_warns_and_skips_what_depends_on_it(world):
    _, app, _, root = world
    checks = diagnose(app, root, root)
    assert checks["project"].status == "warn" and "/use NAME" in checks["project"].hint
    for dependent in ("agent", "remote_tree", "local_repo"):
        assert checks[dependent].status == "skip" and "no project selected" in checks[dependent].detail
    assert checks["projects_root"].status == "ok"


def test_doctor_names_a_folder_the_server_does_not_have(world):
    _, app, _, root = world
    init_repo(root / "local-only")
    checks = diagnose(app, root, root / "local-only")
    assert checks["project"].status == "warn" and 'no project with name "local-only"' in checks["project"].detail


def test_doctor_warns_about_a_missing_clone_and_fails_a_missing_root(world, tmp_path):
    _, app, _, root = world
    checks = diagnose(app, root, None, project="gamma")
    assert checks["local_repo"].status == "warn" and "no local clone yet" in checks["local_repo"].detail
    missing = diagnose(app, tmp_path / "missing", None)
    assert missing["projects_root"].status == "fail" and "projects_root" in missing["projects_root"].hint


def test_doctor_json_carries_the_project_checks(world):
    pairs, app, _, root = world
    with HttpClient("http://testserver", TOKEN, http_client=TestClient(app)) as client:
        report = run_checks(
            client=client, server_url="http://x", verify_tls=True, projects_root=root, here=pairs["alpha"][1],
        )
    document = json.loads(json.dumps(report.to_dict()))
    ids = [c["id"] for c in document["checks"]]
    assert ids[:3] == ["server", "token", "project"] and "projects_root" in ids
