"""/diff and GET /api/v1/changes/{id}/diff through the real HTTP API (in-process)."""

import os

import pytest
from conftest import TOKEN, git, make_service, tree_snapshot, write
from fastapi.testclient import TestClient

from remote_code_assistant.client.commands import default_registry
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.domain.exceptions import ConfigurationError, ServerNotFoundError
from remote_code_assistant.server.api import create_app

AUTH = {"Authorization": f"Bearer {TOKEN}"}


def remote_changes(remote):
    write(remote, "src/services/user_service.py", "def user():\n    return 42\n")
    write(remote, "src/new_feature.py", "NEW = 1\n")
    (remote / "src/legacy/old_service.py").unlink()
    git(remote, "mv", "src/api/old_route.py", "src/api/new_route.py")
    write(remote, "assets/blob.bin", os.urandom(512) + b"\x00")


@pytest.fixture
def api(repo):
    with TestClient(create_app(make_service(repo), TOKEN)) as client:
        yield client


def snapshot_id(api):
    return api.post("/api/v1/changes", headers=AUTH, json={}).json()["change_id"]


# ------------------------------------------------------------------ the API
def test_change_diff_shows_every_change_against_head(repo, api):
    remote_changes(repo)
    response = api.get(f"/api/v1/changes/{snapshot_id(api)}/diff", headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    files = {item["path"]: item for item in body["files"]}
    assert "-    return 1" in files["src/services/user_service.py"]["diff"]
    assert "+    return 42" in files["src/services/user_service.py"]["diff"]
    assert files["src/new_feature.py"]["diff"].startswith("--- /dev/null")
    assert files["src/legacy/old_service.py"]["diff"].startswith("--- a/src/legacy/old_service.py\n+++ /dev/null")
    assert files["assets/blob.bin"]["binary"] is True
    renamed = files["src/api/new_route.py"]
    assert renamed["operation"] == "renamed" and renamed["old_path"] == "src/api/old_route.py"
    assert body["truncated"] is False


def test_change_diff_can_be_limited_to_a_file_or_a_directory(repo, api):
    remote_changes(repo)
    change_id = snapshot_id(api)
    one = api.get(f"/api/v1/changes/{change_id}/diff", headers=AUTH, params={"path": "src/new_feature.py"}).json()
    assert [item["path"] for item in one["files"]] == ["src/new_feature.py"]
    folder = api.get(f"/api/v1/changes/{change_id}/diff", headers=AUTH, params={"path": "src/services/"}).json()
    assert [item["path"] for item in folder["files"]] == ["src/services/user_service.py"]
    assert api.get(f"/api/v1/changes/{change_id}/diff", headers=AUTH, params={"path": "nothing"}).json()["files"] == []


def test_change_diff_is_authenticated_and_unknown_snapshots_are_404(repo, api):
    remote_changes(repo)
    change_id = snapshot_id(api)
    assert api.get(f"/api/v1/changes/{change_id}/diff").status_code == 401
    assert api.get("/api/v1/changes/doesnotexist/diff", headers=AUTH).status_code == 404


def test_a_path_is_only_a_filter_and_is_never_read_from_disk(repo, api):
    remote_changes(repo)
    change_id = snapshot_id(api)
    for path in ("../../etc/passwd", "/etc/passwd", "C:\\Windows\\win.ini"):
        files = api.get(f"/api/v1/changes/{change_id}/diff", headers=AUTH, params={"path": path}).json()["files"]
        assert files == []


def test_large_diffs_are_cut_with_a_notice(repo, monkeypatch):
    monkeypatch.setattr("remote_code_assistant.sync.snapshot_service.MAX_DIFF_CHARS", 50)
    for name in "abc":
        write(repo, f"big_{name}.txt", "line\n" * 40)
    with TestClient(create_app(make_service(repo), TOKEN)) as api:
        body = api.get(f"/api/v1/changes/{snapshot_id(api)}/diff", headers=AUTH).json()
    assert body["truncated"] is True and 1 <= len(body["files"]) < 3


# -------------------------------------------------------------- the command
@pytest.fixture
def session(repo_pair, client_factory):
    remote, local = repo_pair
    connection = client_factory(remote)
    connection.metadata.project = remote.name
    return remote, local, CommandContext(connection, local.parent, default_registry())


def run(context, line):
    context.registry.dispatch(line, context)


def test_diff_shows_what_pull_would_change_locally_and_writes_nothing(session, capsys):
    remote, local, context = session
    remote_changes(remote)
    before = tree_snapshot(local)
    run(context, "/diff")
    out = capsys.readouterr().out
    assert "5 file(s) would change" in out
    assert "--- a/src/services/user_service.py (local)" in out
    assert "+++ b/src/services/user_service.py (remote)" in out
    assert "-    return 1" in out and "+    return 42" in out
    assert "Binary files differ" in out
    assert "src/api/old_route.py -> src/api/new_route.py" in out
    assert "nothing was written" in out and "/pull" in out
    assert tree_snapshot(local) == before


def test_diff_compares_against_the_local_file_not_the_servers_head(session, capsys):
    remote, local, context = session
    write(remote, "README.md", "# demo\nremote line\n")
    write(local, "README.md", "# demo\nlocal line\n")
    run(context, "/diff README.md")
    out = capsys.readouterr().out
    assert "-local line" in out and "+remote line" in out
    assert "CONFLICT" in out  # a local edit that a plain pull would refuse to overwrite


def test_diff_leaves_out_files_that_already_match_and_can_filter_by_path(session, capsys):
    remote, local, context = session
    remote_changes(remote)
    write(local, "src/new_feature.py", "NEW = 1\n")  # already identical locally
    run(context, "/diff src")
    out = capsys.readouterr().out
    assert "src/new_feature.py" not in out
    assert "src/services/user_service.py" in out and "assets/blob.bin" not in out
    run(context, "/diff docs")
    assert "nothing to pull under 'docs'" in capsys.readouterr().out


def test_diff_reports_when_everything_is_in_sync(session, capsys):
    _, _, context = session
    run(context, "/diff")
    assert "no pending changes" in capsys.readouterr().out


def test_diff_remote_shows_the_agents_changes_against_the_servers_last_commit(session, capsys):
    remote, local, context = session
    remote_changes(remote)
    write(local, "src/services/user_service.py", "local edit\n")  # irrelevant to --remote
    run(context, "/diff --remote src/services")
    out = capsys.readouterr().out
    assert "1 changed file(s) under 'src/services'" in out
    assert "-    return 1" in out and "+    return 42" in out
    assert "local edit" not in out


def test_diff_rejects_unknown_options_and_extra_arguments(session):
    _, _, context = session
    with pytest.raises(ConfigurationError):
        run(context, "/diff --bogus")
    with pytest.raises(ConfigurationError):
        run(context, "/diff a b")


def test_diff_against_a_server_without_the_endpoint_says_so(session, monkeypatch):
    remote, _, context = session
    write(remote, "x.txt", "x\n")

    def missing(*args, **kwargs):
        raise ServerNotFoundError("server returned HTTP 404: Not Found")

    monkeypatch.setattr(HttpClient, "change_diff", missing)
    with pytest.raises(ServerNotFoundError, match="older than 3.1"):
        run(context, "/diff --remote")
