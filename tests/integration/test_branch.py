"""/pull --to-branch: the pulled changes land on a new local branch, and that branch is removed again if the apply fails."""

import subprocess

import pytest
import typer
from conftest import git, init_repo, tree_snapshot, write

from remote_code_assistant.cli.pull import pull_and_apply
from remote_code_assistant.domain.exceptions import ApplyError, ConfigurationError
from remote_code_assistant.sync import branch
from remote_code_assistant.sync.applier import FileApplier
from remote_code_assistant.sync.service import PullService


def current(root):
    return git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()


def branches(root):
    """Names of the local branches only (``git branch`` also prints a line for a detached HEAD)."""
    return set(git(root, "for-each-ref", "--format=%(refname:short)", "refs/heads").split())


def remote_changes(remote):
    write(remote, "src/services/user_service.py", "def user():\n    return 42\n")
    write(remote, "src/brand_new/feature.py", "NEW = 1\n")
    write(remote, "docs/added.md", "# added\n")


@pytest.fixture
def pair(repo_pair, client_factory):
    remote, local = repo_pair
    remote_changes(remote)
    return remote, local, client_factory(remote)


# ------------------------------------------------------------------ names and checks
@pytest.mark.parametrize("name", ["-rf", "bad..name", "with space", "ends.lock"])
def test_invalid_branch_names_are_refused(repo_pair, name):
    _, local = repo_pair
    with pytest.raises(ConfigurationError, match="invalid branch name"):
        branch.check_new_branch(local, name)


def test_an_existing_branch_is_never_reused(repo_pair):
    _, local = repo_pair
    git(local, "branch", "rca/taken")
    with pytest.raises(ConfigurationError, match="already exists"):
        branch.check_new_branch(local, "rca/taken")
    assert branches(local) == {"main", "rca/taken"}


def test_a_repository_without_commits_cannot_start_a_branch(tmp_path):
    empty = init_repo(tmp_path / "fresh")
    with pytest.raises(ConfigurationError, match="at least one commit"):
        branch.check_new_branch(empty, "rca/first")


# ------------------------------------------------------------------ switch and undo
def test_create_and_switch_then_undo_returns_to_the_previous_branch(repo_pair):
    _, local = repo_pair
    head = git(local, "rev-parse", "HEAD").strip()
    switch = branch.create_and_switch(local, "rca/review")
    assert current(local) == "rca/review"
    assert switch.previous_branch == "main" and switch.previous_head == head

    branch.undo_switch(local, switch)
    assert current(local) == "main"
    assert branches(local) == {"main"}


def test_undo_returns_a_detached_head_to_the_same_commit(repo_pair):
    _, local = repo_pair
    head = git(local, "rev-parse", "HEAD").strip()
    git(local, "checkout", "-q", "--detach")
    switch = branch.create_and_switch(local, "rca/detached")
    assert switch.previous_branch is None
    branch.undo_switch(local, switch)
    assert git(local, "rev-parse", "HEAD").strip() == head
    assert subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=local, capture_output=True).returncode != 0
    assert branches(local) == {"main"}


def test_uncommitted_local_work_comes_along_to_the_new_branch(repo_pair):
    _, local = repo_pair
    write(local, "README.md", "# edited locally\n")
    write(local, "scratch.txt", "not committed\n")
    before = tree_snapshot(local)
    branch.create_and_switch(local, "rca/with-work")
    assert current(local) == "rca/with-work"
    assert tree_snapshot(local) == before


# ------------------------------------------------------------------ pull
def test_pull_to_branch_applies_the_changes_on_the_new_branch_only(pair, capsys):
    remote, local, client = pair
    main_head = git(local, "rev-parse", "HEAD").strip()

    pull_and_apply(PullService(local, client), yes=True, to_branch="rca/job-1")

    assert current(local) == "rca/job-1"
    assert git(local, "rev-parse", "main").strip() == main_head  # the previous branch is untouched
    assert (local / "src/brand_new/feature.py").read_text() == "NEW = 1\n"
    assert (local / "src/services/user_service.py").read_text() == "def user():\n    return 42\n"
    out = capsys.readouterr().out
    assert "created branch rca/job-1 from main" in out
    assert "You are on rca/job-1" in out and "main is untouched" in out

    git(local, "add", "-A")
    git(local, "commit", "-q", "-m", "review")  # the review branch takes commits like any branch
    assert git(local, "rev-parse", "main").strip() == main_head


def test_a_dry_run_names_the_branch_but_creates_nothing(pair, capsys):
    _, local, client = pair
    pull_and_apply(PullService(local, client), dry_run=True, to_branch="rca/preview")
    assert current(local) == "main"
    assert "rca/preview" not in branches(local)
    assert "on a new branch 'rca/preview'" in capsys.readouterr().out


def test_declining_the_branch_creation_creates_nothing(pair, monkeypatch):
    _, local, client = pair
    monkeypatch.setattr(typer, "confirm", lambda question, default=False: False)
    before = tree_snapshot(local)
    with pytest.raises(typer.Exit):
        pull_and_apply(PullService(local, client), to_branch="rca/declined")
    assert branches(local) == {"main"}
    assert tree_snapshot(local) == before


def test_the_confirmation_names_the_branch_it_will_create(pair, monkeypatch):
    _, local, client = pair
    asked = []
    monkeypatch.setattr(typer, "confirm", lambda question, default=False: asked.append(question) or True)
    pull_and_apply(PullService(local, client), to_branch="rca/asked")
    assert asked == ["\nCreate the LOCAL branch rca/asked and apply 3 change(s) to your working tree?"]


def test_an_existing_branch_name_is_refused_before_anything_is_fetched(pair, monkeypatch):
    _, local, client = pair
    git(local, "branch", "rca/taken")
    service = PullService(local, client)

    def fail(*args, **kwargs):
        pytest.fail("the branch name must be checked before the server is asked for changes")

    monkeypatch.setattr(service, "fetch", fail)
    with pytest.raises(ConfigurationError, match="already exists"):
        pull_and_apply(service, yes=True, to_branch="rca/taken")
    assert current(local) == "main"


def test_a_failed_apply_takes_the_new_branch_back_out(pair, monkeypatch, capsys):
    _, local, client = pair
    before = tree_snapshot(local)
    real = FileApplier._commit_write
    calls = []

    def fail_on_second(self, staged, target):
        calls.append(target)
        if len(calls) == 2:
            raise OSError("disk full")
        real(self, staged, target)

    monkeypatch.setattr(FileApplier, "_commit_write", fail_on_second)
    with pytest.raises(ApplyError):
        pull_and_apply(PullService(local, client), yes=True, to_branch="rca/broken")

    assert current(local) == "main"
    assert "rca/broken" not in branches(local)
    assert tree_snapshot(local) == before  # the working tree is rolled back as well
    assert "removed again" in capsys.readouterr().err


def test_undo_after_a_pull_to_branch_restores_the_tree_on_that_branch(pair):
    from remote_code_assistant.sync.undo import UndoService

    _, local, client = pair
    before = tree_snapshot(local)
    pull_and_apply(PullService(local, client), yes=True, to_branch="rca/undo-me")
    assert tree_snapshot(local) != before

    service = UndoService(local)
    service.apply(service.plan())
    assert tree_snapshot(local) == before
    assert current(local) == "rca/undo-me"  # /undo restores files; it does not switch branches back
