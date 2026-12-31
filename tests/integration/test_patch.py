"""/pull --as-patch: a git-apply-able patch of the pending remote changes that touches nothing in the working tree."""

import pytest
from conftest import git, tree_snapshot, write

from remote_code_assistant.cli.pull import check_patch_target, pull_and_apply
from remote_code_assistant.client.commands import default_registry
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.enums import ConflictStrategy
from remote_code_assistant.domain.exceptions import ConfigurationError, ConflictError
from remote_code_assistant.sync.service import PullService

BINARY = "assets/blob.bin"


def remote_changes(remote):
    write(remote, "src/services/user_service.py", "def user():\n    return 42\n")  # modified
    write(remote, "src/brand_new/feature.py", "NEW = 1\n")  # added in a new directory
    (remote / "src/legacy/old_service.py").unlink()  # deleted
    git(remote, "mv", "src/api/old_route.py", "src/api/new_route.py")  # renamed
    write(remote, BINARY, b"\x00\x01\x02 binary payload")  # cannot be carried in a text patch


@pytest.fixture
def pair(repo_pair, client_factory):
    remote, local = repo_pair
    remote_changes(remote)
    return remote, local, client_factory(remote)


def plan_for(local, client):
    service = PullService(local, client)
    return service, service.prepare(service.fetch())


def expected_after_patch(remote):
    """The remote tree, minus what a text patch cannot carry."""
    return {path: data for path, data in tree_snapshot(remote).items() if path != BINARY}


# ------------------------------------------------------------------ service
def test_patch_writes_nothing_and_git_apply_reproduces_the_remote_tree(pair, tmp_path):
    remote, local, client = pair
    service, plan = plan_for(local, client)
    before = tree_snapshot(local)

    result = service.patch(plan)

    assert tree_snapshot(local) == before  # building the patch never touches the working tree
    assert result.omitted == [(BINARY, "binary or non-UTF-8 content")]
    assert sorted(change.path for change in result.included) == [
        "src/api/new_route.py", "src/brand_new/feature.py", "src/legacy/old_service.py", "src/services/user_service.py",
    ]
    patch_file = tmp_path / "changes.patch"
    patch_file.write_bytes(result.text.encode("utf-8"))

    git(local, "apply", "--check", str(patch_file))  # applies cleanly to the tree it was made for
    git(local, "apply", str(patch_file))
    assert tree_snapshot(local) == expected_after_patch(remote)
    assert git(local, "rev-parse", "HEAD") == git(remote, "rev-parse", "HEAD")  # HEAD untouched by git apply


def test_patch_header_describes_the_rename_so_git_moves_the_file(pair):
    _, local, client = pair
    service, plan = plan_for(local, client)
    text = service.patch(plan).text
    assert "rename from src/api/old_route.py" in text
    assert "rename to src/api/new_route.py" in text
    assert "deleted file mode" in text


def test_a_conflicting_local_edit_blocks_the_patch_under_abort(pair):
    _, local, client = pair
    write(local, "src/services/user_service.py", "my local edit\n")
    service, plan = plan_for(local, client)
    with pytest.raises(ConflictError) as raised:
        service.patch(plan, ConflictStrategy.ABORT)
    assert [c.path for c in raised.value.conflicts] == ["src/services/user_service.py"]


def test_skip_conflicts_leaves_the_conflicting_file_out_and_says_why(pair, tmp_path):
    remote, local, client = pair
    write(local, "src/services/user_service.py", "my local edit\n")
    service, plan = plan_for(local, client)
    result = service.patch(plan, ConflictStrategy.SKIP)
    assert ("src/services/user_service.py", "conflicts with local changes (skipped)") in result.omitted

    patch_file = tmp_path / "skip.patch"
    patch_file.write_bytes(result.text.encode("utf-8"))
    git(local, "apply", str(patch_file))
    assert (local / "src/services/user_service.py").read_text() == "my local edit\n"
    assert (local / "src/brand_new/feature.py").read_text() == "NEW = 1\n"


def test_force_patch_turns_the_local_edit_into_the_remote_content(pair, tmp_path):
    remote, local, client = pair
    write(local, "src/services/user_service.py", "my local edit\n")
    service, plan = plan_for(local, client)
    result = service.patch(plan, ConflictStrategy.FORCE)

    patch_file = tmp_path / "force.patch"
    patch_file.write_bytes(result.text.encode("utf-8"))
    git(local, "apply", str(patch_file))  # the patch starts from the local text, so it applies to it
    assert (local / "src/services/user_service.py").read_text() == "def user():\n    return 42\n"


# ------------------------------------------------------------------ command
def test_as_patch_writes_one_new_file_and_leaves_the_tree_alone(pair, tmp_path, capsys):
    _, local, client = pair
    service = PullService(local, client)
    before = tree_snapshot(local)
    target = tmp_path / "review.patch"

    pull_and_apply(service, as_patch=target)

    assert target.is_file() and b"diff --git" in target.read_bytes()
    assert tree_snapshot(local) == before
    assert git(local, "status", "--porcelain") == ""
    out = capsys.readouterr().out
    assert "Your working tree was not touched" in out
    assert "git apply" in out


def test_as_patch_never_overwrites_an_existing_file(pair, tmp_path):
    _, local, client = pair
    existing = tmp_path / "keep.patch"
    existing.write_text("precious\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="already exists"):
        pull_and_apply(PullService(local, client), as_patch=existing)
    assert existing.read_text(encoding="utf-8") == "precious\n"


def test_as_patch_checks_the_target_before_fetching_anything(pair, tmp_path, monkeypatch):
    _, local, client = pair
    service = PullService(local, client)

    def fail(*args, **kwargs):
        pytest.fail("the target must be checked before the server is asked for changes")

    monkeypatch.setattr(service, "fetch", fail)
    with pytest.raises(ConfigurationError, match="does not exist"):
        pull_and_apply(service, as_patch=tmp_path / "missing-folder" / "x.patch")


def test_as_patch_cannot_be_written_inside_git(pair):
    _, local, _ = pair
    with pytest.raises(ConfigurationError, match="inside .git"):
        check_patch_target(local, local / ".git" / "review.patch")


def test_as_patch_with_a_conflict_under_abort_writes_nothing(pair, tmp_path, capsys):
    _, local, client = pair
    write(local, "src/services/user_service.py", "my local edit\n")
    target = tmp_path / "blocked.patch"
    with pytest.raises(ConflictError) as raised:
        pull_and_apply(PullService(local, client), as_patch=target)
    assert raised.value.exit_code == 4
    assert not target.exists()
    assert "No patch was written" in capsys.readouterr().err


def test_as_patch_says_so_when_only_unpatchable_files_changed(repo_pair, client_factory, tmp_path, capsys):
    remote, local = repo_pair
    write(remote, BINARY, b"\x00 only binary changed")
    target = tmp_path / "empty.patch"
    pull_and_apply(PullService(local, client_factory(remote)), as_patch=target)
    assert not target.exists()
    captured = capsys.readouterr()
    assert "nothing to put in a patch" in captured.out
    assert f"not in the patch: {BINARY} (binary or non-UTF-8 content)" in captured.out + captured.err


def test_as_patch_reports_up_to_date_without_writing(repo_pair, client_factory, tmp_path, capsys):
    remote, local = repo_pair
    write(remote, "same.txt", "identical\n")  # the remote has a file the local clone already holds unchanged
    write(local, "same.txt", "identical\n")
    target = tmp_path / "none.patch"
    pull_and_apply(PullService(local, client_factory(remote)), as_patch=target)
    assert not target.exists()
    assert "already up to date" in capsys.readouterr().out


def test_as_patch_cannot_be_combined_with_options_that_apply(pair):
    _, local, client = pair
    context = CommandContext(client, local.parent, default_registry())
    context.connection.metadata.project = "my-app"
    for option in ("--to-branch rca/x", "--dry-run", "--yes"):
        with pytest.raises(ConfigurationError, match="as-patch"):
            context.registry.dispatch(f"/pull --as-patch out.patch {option}", context)
