"""/undo: restore the local working tree to its state before the last /pull."""

import json
import os

import pytest
import typer
from conftest import git, tree_snapshot, write

from remote_code_assistant.client.commands import default_registry
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.enums import ConflictStrategy
from remote_code_assistant.domain.exceptions import ApplyError, ConfigurationError, ConflictError
from remote_code_assistant.sync.applier import FileApplier
from remote_code_assistant.sync.service import PullService
from remote_code_assistant.sync.undo import UndoService


def remote_changes(remote):
    write(remote, "src/services/user_service.py", "def user():\n    return 42\n")  # modified
    write(remote, "src/brand_new/feature.py", "NEW = 1\n")  # added, in a new directory
    (remote / "src/legacy/old_service.py").unlink()  # deleted
    git(remote, "mv", "src/api/old_route.py", "src/api/new_route.py")  # renamed
    write(remote, "assets/blob.bin", os.urandom(256))


def pull(local, client, strategy=ConflictStrategy.ABORT):
    service = PullService(local, client)
    return service.apply(service.prepare(service.fetch()), strategy)


@pytest.fixture
def pulled(repo_pair, client_factory):
    remote, local = repo_pair
    remote_changes(remote)
    before = tree_snapshot(local)
    client = client_factory(remote)
    pull(local, client)
    assert tree_snapshot(local) == tree_snapshot(remote) != before
    return remote, local, client, before


# ------------------------------------------------------------------ service
def test_undo_restores_the_exact_tree_from_before_the_pull(pulled):
    _, local, _, before = pulled
    head, index = git(local, "rev-parse", "HEAD"), (local / ".git" / "index").read_bytes()
    service = UndoService(local)
    plan = service.plan()
    assert plan is not None and not plan.drifted
    assert {item.path for item in plan.items if item.added_by_pull} == {
        "src/brand_new/feature.py", "src/api/new_route.py", "assets/blob.bin",
    }
    result = service.apply(plan)
    assert tree_snapshot(local) == before
    assert not (local / "src" / "brand_new").exists()  # directories the pull created are pruned too
    assert sorted(result.removed) == sorted(i.path for i in plan.items if i.added_by_pull)
    assert git(local, "rev-parse", "HEAD") == head and (local / ".git" / "index").read_bytes() == index


def test_a_second_undo_has_nothing_to_do(pulled):
    _, local, _, _ = pulled
    service = UndoService(local)
    service.apply(service.plan())
    assert service.plan() is None


def test_undo_without_any_pull_has_nothing_to_do(repo_pair):
    assert UndoService(repo_pair[1]).plan() is None


def test_undo_walks_back_through_earlier_pulls_one_at_a_time(repo_pair, client_factory):
    remote, local = repo_pair
    client = client_factory(remote)
    start = tree_snapshot(local)
    write(remote, "first.txt", "1\n")
    pull(local, client)
    after_first = tree_snapshot(local)
    write(remote, "second.txt", "2\n")
    pull(local, client)
    service = UndoService(local)
    service.apply(service.plan())
    assert tree_snapshot(local) == after_first
    service.apply(service.plan())
    assert tree_snapshot(local) == start
    assert service.plan() is None


def test_files_edited_after_the_pull_block_undo_unless_forced(pulled):
    _, local, _, before = pulled
    write(local, "src/services/user_service.py", "my later edit\n")
    snapshot = tree_snapshot(local)
    service = UndoService(local)
    plan = service.plan()
    assert [(i.path, i.drift) for i in plan.drifted] == [("src/services/user_service.py", "modified since the pull")]
    with pytest.raises(ConflictError) as raised:
        service.apply(plan)
    assert [c.path for c in raised.value.conflicts] == ["src/services/user_service.py"]
    assert tree_snapshot(local) == snapshot  # nothing was touched, not even the unrelated files

    result = service.apply(plan, force=True)
    assert tree_snapshot(local) == before
    kept = result.backup_dir / "files" / "src" / "services" / "user_service.py"
    assert kept.read_text() == "my later edit\n"  # what --force overwrote is recoverable


def test_added_files_changed_after_the_pull_are_drift_and_removed_ones_need_no_undo(pulled):
    _, local, _, _ = pulled
    write(local, "src/brand_new/feature.py", "changed\n")
    (local / "assets" / "blob.bin").unlink()
    plan = UndoService(local).plan()
    assert {i.path: i.drift for i in plan.drifted} == {"src/brand_new/feature.py": "modified since the pull"}
    assert "assets/blob.bin" in plan.already_original


def test_a_file_the_user_already_put_back_is_left_alone(pulled):
    _, local, _, before = pulled
    write(local, "src/services/user_service.py", before["src/services/user_service.py"])
    plan = UndoService(local).plan()
    assert "src/services/user_service.py" in plan.already_original
    assert all(item.path != "src/services/user_service.py" for item in plan.items)


def test_undo_is_all_or_nothing(pulled, monkeypatch):
    _, local, _, _ = pulled
    snapshot = tree_snapshot(local)
    real = FileApplier._commit_write
    calls = []

    def fail_on_second(self, staged, target):
        calls.append(target)
        if len(calls) == 2:
            raise OSError("disk full")
        real(self, staged, target)

    monkeypatch.setattr(FileApplier, "_commit_write", fail_on_second)
    service = UndoService(local)
    with pytest.raises(ApplyError):
        service.apply(service.plan())
    assert tree_snapshot(local) == snapshot
    monkeypatch.undo()
    assert service.plan() is not None  # still offered: it was not marked undone


def test_pulls_from_before_3_1_have_no_record_to_undo(repo_pair, client_factory):
    remote, local = repo_pair
    write(remote, "new.txt", "x\n")
    pull(local, client_factory(remote))
    for meta in (local / ".git" / "rca" / "backups").glob("*/meta.json"):
        meta.unlink()  # what a 3.0 transaction looks like
    assert UndoService(local).plan() is None


def test_a_missing_backup_stops_undo_before_changing_anything(pulled):
    _, local, _, _ = pulled
    snapshot = tree_snapshot(local)
    for backup in (local / ".git" / "rca" / "backups").glob("*/files/src/services/user_service.py"):
        backup.unlink()
    with pytest.raises(ApplyError, match="backup"):
        UndoService(local).plan()
    assert tree_snapshot(local) == snapshot


def test_a_tampered_manifest_cannot_reach_outside_the_clone(pulled, tmp_path):
    _, local, _, _ = pulled
    manifest = next((local / ".git" / "rca" / "backups").glob("*/manifest.json"))
    entries = json.loads(manifest.read_text())
    entries[0]["path"] = "../outside.txt"
    manifest.write_text(json.dumps(entries))
    with pytest.raises(Exception, match="outside|traversal|unsafe|\\.\\."):
        UndoService(local).plan()
    assert not (tmp_path / "outside.txt").exists()


def test_undo_records_what_the_pull_wrote_in_the_manifest(pulled):
    _, local, _, _ = pulled
    manifest = next((local / ".git" / "rca" / "backups").glob("*/manifest.json"))
    entries = {e["path"]: e for e in json.loads(manifest.read_text())}
    assert entries["src/legacy/old_service.py"]["written_sha256"] is None  # a delete
    assert len(entries["src/services/user_service.py"]["written_sha256"]) == 64


# ------------------------------------------------------------------ command
@pytest.fixture
def context(pulled):
    _, local, client, before = pulled
    client.metadata.project = "my-app"
    return CommandContext(client, local.parent, default_registry()), local, before


def test_undo_command_previews_confirms_and_restores(context, capsys, monkeypatch):
    ctx, local, before = context
    after = tree_snapshot(local)
    ctx.registry.dispatch("/undo --dry-run", ctx)
    out = capsys.readouterr().out
    assert "changed 6 file(s)" in out and "remove   src/brand_new/feature.py" in out
    assert "restore  src/services/user_service.py" in out and "nothing was written" in out
    assert tree_snapshot(local) == after

    monkeypatch.setattr(typer, "confirm", lambda question, default=False: False)
    with pytest.raises(typer.Exit):
        ctx.registry.dispatch("/undo", ctx)
    assert tree_snapshot(local) == after

    asked = []
    monkeypatch.setattr(typer, "confirm", lambda question, default=False: asked.append(question) or True)
    ctx.registry.dispatch("/undo", ctx)
    assert asked == ["\nRestore 6 file(s) in your LOCAL working tree to their state before the last /pull?"]
    assert "[local] restored 3 file(s), removed 3." in capsys.readouterr().out
    assert tree_snapshot(local) == before
    ctx.registry.dispatch("/undo --yes", ctx)
    assert "nothing to undo" in capsys.readouterr().out


def test_undo_command_refuses_drifted_files_with_the_conflict_exit_code(context, capsys):
    ctx, local, _ = context
    write(local, "src/services/user_service.py", "later\n")
    ctx.registry.dispatch("/undo --dry-run", ctx)
    assert "[MODIFIED SINCE THE PULL]" in capsys.readouterr().out
    with pytest.raises(ConflictError) as raised:
        ctx.registry.dispatch("/undo --yes", ctx)
    assert raised.value.exit_code == 4
    assert "Nothing was restored" in capsys.readouterr().err
    assert (local / "src/services/user_service.py").read_text() == "later\n"
    ctx.registry.dispatch("/undo --yes --force", ctx)
    assert "OVERWRITE 1 file(s)" in capsys.readouterr().err


def test_undo_command_needs_no_server_and_rejects_unknown_options(context, monkeypatch):
    ctx, _, _ = context

    def fail(*args, **kwargs):
        pytest.fail("/undo must not contact the server")

    monkeypatch.setattr(ctx.connection, "_request", fail)
    ctx.registry.dispatch("/undo --dry-run", ctx)
    with pytest.raises(ConfigurationError):
        ctx.registry.dispatch("/undo --bogus", ctx)
    with pytest.raises(ConfigurationError):
        ctx.registry.dispatch("/undo now", ctx)


def test_pull_tells_the_user_how_to_take_it_back(repo_pair, client_factory, capsys):
    remote, local = repo_pair
    write(remote, "new.txt", "x\n")
    ctx = CommandContext(client_factory(remote), local.parent, default_registry())
    ctx.connection.metadata.project = "my-app"
    ctx.registry.dispatch("/pull --yes", ctx)
    assert "/undo" in capsys.readouterr().out
