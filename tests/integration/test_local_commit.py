"""Local /commit: commit, in the local clone, exactly the files the last /pull wrote. Hooks run; nothing is pushed."""

import json
import subprocess

import pytest
import typer
from conftest import TOKEN, git, write
from typer.testing import CliRunner

from remote_code_assistant.cli.main import app
from remote_code_assistant.client.commands import default_registry
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.domain.exceptions import ApplyError, ConfigurationError, GitCommandError
from remote_code_assistant.sync.localcommit import LocalCommitService
from remote_code_assistant.sync.service import PullService

PULLED_PATHS = [
    "src/api/new_route.py",
    "src/api/old_route.py",
    "src/brand_new/feature.py",
    "src/legacy/old_service.py",
    "src/services/user_service.py",
]


def remote_changes(remote):
    write(remote, "src/services/user_service.py", "def user():\n    return 42\n")  # modified
    write(remote, "src/brand_new/feature.py", "NEW = 1\n")  # added in a new directory
    (remote / "src/legacy/old_service.py").unlink()  # deleted
    git(remote, "mv", "src/api/old_route.py", "src/api/new_route.py")  # renamed


def pull(local, client):
    service = PullService(local, client)
    return service.apply(service.prepare(service.fetch()))


def has_commit(repo, sha):
    return subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo, capture_output=True).returncode == 0


@pytest.fixture
def pulled(repo_pair, client_factory):
    remote, local = repo_pair
    remote_changes(remote)
    pull(local, client_factory(remote))
    return remote, local


def offline_context(local):
    """A command context whose client would fail loudly if a test reached a server it should not."""
    context = CommandContext(HttpClient("http://unreachable.invalid", TOKEN), local.parent, default_registry())
    context.connection.metadata.project = "my-app"
    return context


# ------------------------------------------------------------------ service
def test_there_is_nothing_to_commit_before_any_pull(repo_pair):
    assert LocalCommitService(repo_pair[1]).plan() is None


def test_commit_takes_exactly_the_pulled_files_and_leaves_other_local_work_alone(pulled):
    remote, local = pulled
    write(local, "notes.txt", "my scratch\n")  # untracked, never pulled
    service = LocalCommitService(local)
    plan = service.plan()
    assert [item.path for item in plan.items] == PULLED_PATHS
    assert plan.unchanged == []

    outcome = service.commit(plan, "Apply remote work")

    assert outcome.files == len(PULLED_PATHS) and outcome.branch == "main"
    assert git(local, "rev-parse", "HEAD").strip() == outcome.commit
    changed = git(local, "show", "--no-renames", "--name-status", "--format=", "HEAD").split("\n")
    assert sorted(line for line in changed if line) == sorted(
        [
            "A\tsrc/api/new_route.py",
            "D\tsrc/api/old_route.py",
            "A\tsrc/brand_new/feature.py",
            "D\tsrc/legacy/old_service.py",
            "M\tsrc/services/user_service.py",
        ]
    )
    assert git(local, "status", "--porcelain") == "?? notes.txt\n"


def test_a_second_commit_of_the_same_pull_is_refused_by_its_record(pulled):
    _, local = pulled
    service = LocalCommitService(local)
    service.commit(service.plan(), "first")
    again = service.plan()
    assert again.already_committed is True
    assert len(git(local, "log", "--oneline").splitlines()) == 2  # the initial commit and the one commit


def test_a_pull_that_was_committed_by_hand_has_nothing_left_for_rca_to_commit(pulled, capsys):
    _, local = pulled
    git(local, "add", "-A")
    git(local, "commit", "-q", "-m", "done with git")
    plan = LocalCommitService(local).plan()
    assert plan.items == [] and plan.already_committed is False
    assert plan.unchanged == PULLED_PATHS  # every pulled file already matches HEAD

    context = offline_context(local)
    context.registry.dispatch('/commit -m "again" --yes', context)
    assert "already match HEAD" in capsys.readouterr().out


def test_only_the_last_pull_is_offered_for_commit(repo_pair, client_factory):
    remote, local = repo_pair
    client = client_factory(remote)
    write(remote, "first.txt", "1\n")
    pull(local, client)
    write(remote, "second.txt", "2\n")
    pull(local, client)
    plan = LocalCommitService(local).plan()
    assert [item.path for item in plan.items] == ["second.txt"]


def test_a_hook_can_refuse_the_commit_and_the_pull_stays_committable(pulled, tmp_path):
    _, local = pulled
    log = tmp_path / "hook.log"
    hook = local / ".git" / "hooks" / "pre-commit"
    hook.write_bytes(f'#!/bin/sh\necho ran >> "{log.as_posix()}"\nexit 1\n'.encode())
    hook.chmod(0o755)  # git ignore non-executable hooks on POSIX
    head = git(local, "rev-parse", "HEAD").strip()
    service = LocalCommitService(local)

    with pytest.raises(GitCommandError):
        service.commit(service.plan(), "blocked by the hook")

    assert log.read_text(encoding="utf-8").strip() == "ran"  # the hook really ran
    assert git(local, "rev-parse", "HEAD").strip() == head
    retry = service.plan()
    assert retry.already_committed is False and len(retry.items) == len(PULLED_PATHS)

    hook.unlink()
    outcome = service.commit(retry, "after the hook was removed")
    assert git(local, "rev-parse", "HEAD").strip() == outcome.commit


def test_a_rejected_hook_does_not_change_previously_staged_content(pulled):
    _, local = pulled
    path = PULLED_PATHS[0]
    pulled_content = (local / path).read_bytes()
    write(local, path, b"content staged before the pull commit\n")
    git(local, "add", "--", path)
    before = git(local, "show", f":{path}")
    write(local, path, pulled_content)
    hook = local / ".git" / "hooks" / "pre-commit"
    hook.write_bytes(b"#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)  # git ignore non-executable hooks on POSIX

    with pytest.raises(GitCommandError):
        LocalCommitService(local).commit(LocalCommitService(local).plan(), "blocked")

    assert git(local, "show", f":{path}") == before


def test_the_author_can_be_set_and_a_bad_one_is_refused_before_anything_is_written(pulled):
    _, local = pulled
    service = LocalCommitService(local)
    head = git(local, "rev-parse", "HEAD").strip()
    with pytest.raises(ConfigurationError, match="Name <email>"):
        service.commit(service.plan(), "bad author", author="no email here")
    assert git(local, "rev-parse", "HEAD").strip() == head

    service.commit(service.plan(), "with author", author="Reviewer <reviewer@example.com>")
    assert git(local, "log", "-1", "--format=%an <%ae>") == "Reviewer <reviewer@example.com>\n"


def test_an_unreadable_pull_record_is_reported_instead_of_guessed(pulled):
    _, local = pulled
    manifest = next((local / ".git" / "rca" / "backups").glob("*/manifest.json"))
    manifest.write_text("not json", encoding="utf-8")
    with pytest.raises(ApplyError, match="unreadable"):
        LocalCommitService(local).plan()


def test_the_record_of_a_commit_is_written_next_to_the_pull(pulled):
    _, local = pulled
    service = LocalCommitService(local)
    outcome = service.commit(service.plan(), "recorded")
    record = next((local / ".git" / "rca" / "backups").glob("*/committed"))
    assert record.read_text(encoding="utf-8") == outcome.commit
    manifest = json.loads(next((local / ".git" / "rca" / "backups").glob("*/manifest.json")).read_text("utf-8"))
    assert {entry["path"] for entry in manifest} == set(PULLED_PATHS)


# ------------------------------------------------------------------ never pushes
def test_committing_never_pushes_to_the_origin(pulled):
    _, local = pulled
    origin = git(local, "remote", "get-url", "origin").strip()
    origin_head = git(origin, "rev-parse", "HEAD").strip()
    service = LocalCommitService(local)
    outcome = service.commit(service.plan(), "stays local")
    assert git(origin, "rev-parse", "HEAD").strip() == origin_head
    assert not has_commit(origin, outcome.commit)


# ------------------------------------------------------------------ command
def test_commit_command_commits_with_the_message_and_never_contacts_the_server(pulled, monkeypatch, capsys):
    _, local = pulled
    context = offline_context(local)

    def fail(*args, **kwargs):
        pytest.fail("/commit must not contact the server")

    monkeypatch.setattr(context.connection, "_request", fail)
    context.registry.dispatch('/commit -m "Apply remote work" --yes', context)

    assert git(local, "log", "-1", "--format=%s") == "Apply remote work\n"
    out = capsys.readouterr().out
    assert "[local] committed" in out and "Nothing was pushed." in out


def test_commit_command_asks_first_and_writes_nothing_when_declined(pulled, monkeypatch):
    _, local = pulled
    context = offline_context(local)
    head = git(local, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(typer, "confirm", lambda question, default=False: False)
    with pytest.raises(typer.Exit):
        context.registry.dispatch('/commit -m "declined"', context)
    assert git(local, "rev-parse", "HEAD").strip() == head


def test_commit_command_needs_a_message(pulled):
    _, local = pulled
    context = offline_context(local)
    with pytest.raises(ConfigurationError, match="requires a message"):
        context.registry.dispatch("/commit --yes", context)


def test_commit_command_says_when_no_pull_is_on_record(repo_pair, capsys):
    _, local = repo_pair
    context = offline_context(local)
    context.registry.dispatch('/commit -m "nothing" --yes', context)
    assert "no /pull is on record" in capsys.readouterr().out


def test_commit_command_refuses_to_commit_the_same_pull_twice(pulled, capsys):
    _, local = pulled
    context = offline_context(local)
    context.registry.dispatch('/commit -m "once" --yes', context)
    capsys.readouterr()
    context.registry.dispatch('/commit -m "twice" --yes', context)
    assert "already committed" in capsys.readouterr().out
    assert git(local, "log", "-1", "--format=%s") == "once\n"


def test_rca_commit_does_not_need_a_reachable_server(pulled, monkeypatch):
    _, local = pulled
    monkeypatch.chdir(local)  # the clone is the one the current directory is in
    result = CliRunner().invoke(
        app,
        [
            "--server",
            "http://127.0.0.1:1",
            "commit",
            "-m",
            "offline local commit",
            "--yes",
        ],
    )
    assert result.exit_code == 0, result.output
    assert git(local, "log", "-1", "--format=%s") == "offline local commit\n"
