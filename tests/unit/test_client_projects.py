"""R5 (3.4), client side: choosing the project, mapping it to a clone, switching, and never mixing clones up."""

import json
from contextlib import suppress

import httpx
import pytest
from conftest import TOKEN, copilot_agent_config, make_repo_pair, make_service, write
from fastapi.testclient import TestClient

from remote_code_assistant.client.doctor import run_checks
from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.client.projects import choose_project, local_mappings
from remote_code_assistant.client.shell import open_context
from remote_code_assistant.config import Settings
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.models import ClientMetadata
from remote_code_assistant.server.api import create_app
from remote_code_assistant.server.projects import ProjectRegistry, ProjectRuntime


@pytest.fixture
def world(tmp_path):
    """Two projects: ``{name: (server clone, local clone)}`` and a server exposing both."""
    pairs = {name: make_repo_pair(tmp_path, name) for name in ("alpha", "beta")}
    registry = ProjectRegistry([
        ProjectRuntime(name, make_service(remote), None, copilot_agent_config()) for name, (remote, _) in pairs.items()
    ])
    return pairs, create_app(registry, TOKEN)


def settings_for(pairs, *, here, mapped=("alpha", "beta"), use=None):
    return Settings.model_validate({
        "client": {"server_url": "http://localhost", "project": str(pairs[here][1]), "use": use},
        "projects": {name: {"local_path": str(pairs[name][1])} for name in mapped},
    })


@pytest.fixture
def session(world, monkeypatch):
    """``open_session(settings)`` -> a context manager like ``open_context``, against the two-project server."""
    pairs, app = world

    def open_session(settings):
        connection = HttpClient(
            "http://testserver", TOKEN, metadata=ClientMetadata(), http_client=TestClient(app),
        )
        monkeypatch.setattr("remote_code_assistant.client.shell.HttpClient", lambda *a, **k: connection)
        return open_context(settings)

    return open_session


def run_line(context, line):
    context.registry.dispatch(line, context)


# ---------------------------------------------------------------- choose_project
def test_one_project_is_chosen_without_a_mapping(tmp_path):
    assert choose_project(["only"], use=None, mappings={}, here=tmp_path) == ("only", tmp_path)
    mapped = tmp_path / "clone"
    assert choose_project(["only"], use=None, mappings={"only": mapped}, here=tmp_path) == ("only", mapped)


def test_an_explicit_choice_must_exist_and_uses_its_mapping_or_the_current_clone(tmp_path):
    clone = tmp_path / "clone"
    assert choose_project(["a", "b"], use="b", mappings={"b": clone}, here=tmp_path) == ("b", clone)
    assert choose_project(["a", "b"], use="b", mappings={}, here=tmp_path) == ("b", tmp_path)
    with pytest.raises(ConfigurationError, match=r"unknown project 'c'; the server exposes: a, b"):
        choose_project(["a", "b"], use="c", mappings={}, here=tmp_path)


def test_with_several_projects_the_clone_you_are_in_decides(world):
    pairs, _ = world
    mappings = {name: local for name, (_, local) in pairs.items()}
    assert choose_project(["alpha", "beta"], use=None, mappings=mappings, here=pairs["beta"][1]) == (
        "beta", pairs["beta"][1],
    )
    # a folder inside the clone counts as being in the clone
    inside = pairs["alpha"][1] / "src"
    assert choose_project(["alpha", "beta"], use=None, mappings=mappings, here=inside)[0] == "alpha"


def test_without_a_mapping_for_this_clone_the_client_asks_instead_of_guessing(world, tmp_path):
    pairs, _ = world
    with pytest.raises(ConfigurationError) as raised:
        choose_project(["alpha", "beta"], use=None, mappings={}, here=pairs["alpha"][1])
    message = str(raised.value)
    assert "exposes 2 projects (alpha, beta)" in message and "--use NAME" in message
    assert "[projects.alpha]" in message and "local_path" in message
    # a mapping that is for a different clone does not help either
    with pytest.raises(ConfigurationError, match="none is mapped to this clone"):
        choose_project(["alpha", "beta"], use=None, mappings={"beta": pairs["beta"][1]}, here=tmp_path)


def test_two_projects_mapped_to_one_clone_are_ambiguous(world):
    pairs, _ = world
    clone = pairs["alpha"][1]
    with pytest.raises(ConfigurationError, match=r"several projects map to this clone \(alpha, beta\)"):
        choose_project(["alpha", "beta"], use=None, mappings={"alpha": clone, "beta": clone}, here=clone)


def test_a_server_that_offers_nothing_is_an_error(tmp_path):
    with pytest.raises(ConfigurationError, match="exposes no project"):
        choose_project([], use=None, mappings={}, here=tmp_path)


def test_mappings_come_from_the_local_path_entries_only(tmp_path):
    settings = Settings.model_validate({"projects": {
        "a": {"local_path": "~/clone-a"}, "b": {"path": "/srv/b"}, "c": {"enabled": False},
    }})
    assert list(local_mappings(settings)) == ["a"]
    assert "~" not in str(local_mappings(settings)["a"])  # expanded


# ---------------------------------------------------------------- opening a session
def test_the_session_starts_on_the_project_that_matches_the_current_clone(world, session):
    pairs, _ = world
    with session(settings_for(pairs, here="beta")) as context:
        assert context.project == "beta" and context.local_project == pairs["beta"][1]
        assert context.projects == ["alpha", "beta"]
        assert context.connection.metadata.project == "beta"


def test_use_selects_a_project_even_without_a_mapping(world, session):
    pairs, _ = world
    settings = settings_for(pairs, here="alpha", mapped=(), use="alpha")
    with session(settings) as context:
        assert context.project == "alpha" and context.local_project == pairs["alpha"][1]


def test_a_session_on_a_several_project_server_needs_a_choice(world, session):
    pairs, _ = world
    with pytest.raises(ConfigurationError, match="--use NAME"):
        with session(settings_for(pairs, here="alpha", mapped=())):
            pytest.fail("no session may open without a project")


# ---------------------------------------------------------------- /use and /projects
def test_use_switches_the_project_and_its_clone_together(world, session, capsys):
    pairs, _ = world
    write(pairs["alpha"][0], "from-alpha.txt", "a\n")
    with session(settings_for(pairs, here="beta")) as context:
        run_line(context, "/status")
        assert "no pending changes" in capsys.readouterr().out
        context.capabilities = object()  # whatever the server said about beta must not outlive the switch
        run_line(context, "/use alpha")
        out = capsys.readouterr().out
        assert "using project 'alpha'" in out and str(pairs["alpha"][1]) in out
        assert context.project == "alpha" and context.local_project == pairs["alpha"][1]
        assert context.capabilities is None
        run_line(context, "/status")
        assert "from-alpha.txt" in capsys.readouterr().out
        run_line(context, "/use beta")
        assert context.project == "beta" and context.local_project == pairs["beta"][1]


def test_switching_needs_a_mapping_and_leaves_the_session_alone_when_it_fails(world, session):
    pairs, _ = world
    settings = settings_for(pairs, here="beta", mapped=("beta",), use="beta")
    with session(settings) as context:
        with pytest.raises(ConfigurationError) as raised:
            run_line(context, "/use alpha")
        assert "no local mapping for project 'alpha'" in str(raised.value)
        assert "[projects.alpha]" in str(raised.value)
        assert context.project == "beta" and context.local_project == pairs["beta"][1]
        run_line(context, "/use beta")  # naming the project already in use is always fine


def test_switching_to_a_mapping_that_is_not_a_clone_is_refused(world, session, tmp_path):
    pairs, _ = world
    plain = tmp_path / "not-a-clone"
    plain.mkdir()
    settings = settings_for(pairs, here="beta")
    settings.projects["alpha"].local_path = plain
    with session(settings) as context:
        with pytest.raises(ConfigurationError, match="local_path of project 'alpha' is not usable"):
            run_line(context, "/use alpha")
        assert context.project == "beta"


def test_use_rejects_unknown_projects_and_lists_what_exists(world, session):
    pairs, _ = world
    with session(settings_for(pairs, here="beta")) as context:
        with pytest.raises(ConfigurationError, match=r"unknown project 'gamma'.*available: alpha, beta"):
            run_line(context, "/use gamma")


def test_projects_shows_the_mapping_of_each_and_the_one_in_use(world, session, capsys):
    pairs, _ = world
    with session(settings_for(pairs, here="beta", mapped=("beta",))) as context:
        run_line(context, "/projects")
        lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "[remote] projects:"
    assert any(line.startswith("  alpha") and "(no local mapping)" in line for line in lines)
    assert any(line.startswith("  beta") and str(pairs["beta"][1]) in line and "(in use)" in line for line in lines)


def test_info_names_the_other_projects_and_the_token_limits(world, session, capsys):
    pairs, _ = world
    with session(settings_for(pairs, here="beta")) as context:
        run_line(context, "/info")
    out = capsys.readouterr().out
    assert "Others" in out and "alpha" in out and "/use NAME to switch" in out


# ---------------------------------------------------------------- a pull lands in the clone of its project
def test_a_pull_applies_to_the_clone_of_the_project_in_use(world, session):
    pairs, _ = world
    write(pairs["alpha"][0], "from-alpha.txt", "alpha content\n")
    write(pairs["beta"][0], "from-beta.txt", "beta content\n")
    with session(settings_for(pairs, here="alpha")) as context:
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
        self.requests.append((request.method, request.url.path, dict(request.url.params)))
        return httpx.Response(404, json={"detail": "nothing here"})

    def client(self, project):
        return HttpClient(
            "http://testserver", "t", metadata=ClientMetadata(project=project),
            http_client=httpx.Client(transport=httpx.MockTransport(self.handle), base_url="http://testserver"),
        )


def test_every_project_scoped_call_names_the_project_and_the_two_global_ones_do_not():
    recorder = Recorder()
    client = recorder.client("alpha")
    calls = (
        client.status, client.detailed_status, client.create_change_set, client.jobs, client.capabilities,
        lambda: client.get_change_set("c"), lambda: client.change_diff("c"), lambda: client.change_diff("c", "src"),
        lambda: client.job("j"), lambda: client.job_logs("j", 0), lambda: client.job_changes("j"),
        lambda: client.cancel_job("j"), client.health, client.projects,
    )
    for call in calls:
        try:
            call()
        except Exception:  # every answer is a 404; only what was asked matters here
            pass
    with suppress(Exception):  # the stream also fails with the 404
        list(client.stream_job("j", 3))
    scoped = [(path, params) for _, path, params in recorder.requests if path not in ("/health", "/api/v1/projects")]
    assert scoped and all(params.get("project") == "alpha" for _, params in scoped), scoped
    assert [params for _, path, params in recorder.requests if path in ("/health", "/api/v1/projects")] == [{}, {}]
    assert any(path.endswith("/stream") for path, _ in scoped)
    assert ("/api/v1/changes/c/diff", {"path": "src", "project": "alpha"}) in scoped


def test_without_a_selected_project_nothing_extra_is_sent():
    recorder = Recorder()
    client = recorder.client(None)
    for call in (client.status, client.jobs, lambda: client.change_diff("c")):
        try:
            call()
        except Exception:
            pass
    assert [params for _, _, params in recorder.requests] == [{"include_untracked": "true"}, {}, {}]


# ---------------------------------------------------------------- /doctor
def diagnose(app, local, **options):
    with HttpClient("http://testserver", TOKEN, http_client=TestClient(app)) as client:
        return {c.id: c for c in run_checks(
            client=client, server_url="http://127.0.0.1:8765", verify_tls=True, local_project=local, **options,
        ).checks}


def test_doctor_chooses_the_project_like_a_session_does(world):
    pairs, app = world
    mappings = {name: local for name, (_, local) in pairs.items()}
    checks = diagnose(app, pairs["beta"][1], mappings=mappings)
    assert checks["project"].status == "ok" and checks["project"].detail.startswith("beta ->")
    assert str(pairs["beta"][1]) in checks["local_repo"].detail  # the clone of the chosen project is the one checked
    assert checks["remote_tree"].status == "ok" and "clean" in checks["remote_tree"].detail
    explicit = diagnose(app, pairs["beta"][1], use="alpha", mappings=mappings)
    assert explicit["project"].detail.startswith("alpha ->")
    assert str(pairs["alpha"][1]) in explicit["local_repo"].detail


def test_doctor_reports_an_unmade_choice_and_skips_what_depends_on_it(world):
    pairs, app = world
    checks = diagnose(app, pairs["beta"][1])
    assert checks["token"].status == "ok"
    assert checks["project"].status == "fail" and "exposes 2 projects" in checks["project"].detail
    assert "--use" in checks["project"].hint and "local_path" in checks["project"].hint
    for dependent in ("agent", "remote_tree"):
        assert checks[dependent].status == "skip" and "no project selected" in checks[dependent].detail
    assert checks["local_repo"].status == "ok"  # checks that need no project still run


def test_doctor_json_carries_the_project_check(world):
    pairs, app = world
    with HttpClient("http://testserver", TOKEN, http_client=TestClient(app)) as client:
        report = run_checks(
            client=client, server_url="http://x", verify_tls=True, local_project=pairs["alpha"][1], use="alpha",
        )
    document = json.loads(json.dumps(report.to_dict()))
    assert [c["id"] for c in document["checks"]][:3] == ["server", "token", "project"]
