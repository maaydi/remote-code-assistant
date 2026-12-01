"""Producer -> consumer synchronisation through the real HTTP API (in-process)."""

import base64
import hashlib
import json
import os
import socket

import pytest
from conftest import can_symlink, git, tree_snapshot, write

from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.domain.enums import ConflictStrategy, FileOperation
from remote_code_assistant.domain.exceptions import (
    ApplyError,
    AuthenticationError,
    ChecksumMismatchError,
    ConflictError,
    PathValidationError,
    ServerUnavailableError,
    SymlinkTraversalError,
)
from remote_code_assistant.domain.models import ChangeSet, FileChange
from remote_code_assistant.sync.applier import FileApplier
from remote_code_assistant.sync.service import PullService


def _make_typical_changes(producer):
    write(producer, "src/services/user_service.py", "def user():\n    return 42\n")
    write(producer, "src/utils/validation.py", "def valid():\n    return True\n")
    (producer / "src/legacy/old_service.py").unlink()
    git(producer, "mv", "src/api/old_route.py", "src/api/new_route.py")
    write(producer, "assets/data.bin", os.urandom(4096))
    write(producer, "dir with space/ünïcödé ✓.txt", "hello\n")
    write(producer, "empty.txt", b"")


def _sync(consumer, client, strategy=ConflictStrategy.ABORT):
    service = PullService(consumer, client)
    plan = service.prepare(service.fetch())
    return service.apply(plan, strategy)


def _status(repo):
    return git(repo, "status", "--porcelain=v1", "--untracked-files=all")


def test_full_synchronisation_reproduces_producer_tree(repo_pair, client_factory):
    producer, consumer = repo_pair
    _make_typical_changes(producer)

    result = _sync(consumer, client_factory(producer))

    assert tree_snapshot(consumer) == tree_snapshot(producer)
    counts = result.counts()
    assert counts[FileOperation.MODIFIED] == 1
    assert counts[FileOperation.DELETED] == 1
    assert counts[FileOperation.RENAMED] == 1
    assert counts[FileOperation.ADDED] == 4
    # Consumer never stages or commits; HEAD is unchanged.
    assert git(consumer, "rev-parse", "HEAD") == git(producer, "rev-parse", "HEAD")
    git(consumer, "add", "-A")
    git(producer, "add", "-A")
    assert git(consumer, "write-tree") == git(producer, "write-tree")


def test_second_pull_is_a_no_op(repo_pair, client_factory):
    producer, consumer = repo_pair
    _make_typical_changes(producer)
    client = client_factory(producer)
    _sync(consumer, client)
    before = tree_snapshot(consumer)
    result = _sync(consumer, client)
    assert result.applied == [] and len(result.up_to_date) == 7
    assert tree_snapshot(consumer) == before


def test_conflicting_local_change_aborts_whole_batch(repo_pair, client_factory):
    producer, consumer = repo_pair
    _make_typical_changes(producer)
    write(consumer, "src/services/user_service.py", "local edit\n")
    before = tree_snapshot(consumer)

    with pytest.raises(ConflictError) as exc_info:
        _sync(consumer, client_factory(producer))
    assert [c.path for c in exc_info.value.conflicts] == ["src/services/user_service.py"]
    assert tree_snapshot(consumer) == before


def test_conflict_kinds(repo_pair, client_factory):
    producer, consumer = repo_pair
    write(producer, "README.md", "# producer\n")
    (producer / "docs/guide.txt").unlink()
    write(producer, "new.txt", "producer new\n")
    (consumer / "README.md").unlink()  # deleted locally, modified remotely
    write(consumer, "docs/guide.txt", "local guide\n")  # modified locally, deleted remotely
    write(consumer, "new.txt", "local new\n")  # created on both sides differently

    service = PullService(consumer, client_factory(producer))
    plan = service.prepare(service.fetch())
    reasons = {c.path: c.reason for c in plan.conflicts}
    assert "deleted locally" in reasons["README.md"]
    assert "lost by deletion" in reasons["docs/guide.txt"]
    assert "already exists" in reasons["new.txt"]


def test_skip_conflicts_applies_the_rest(repo_pair, client_factory):
    producer, consumer = repo_pair
    _make_typical_changes(producer)
    write(consumer, "src/services/user_service.py", "local edit\n")

    result = _sync(consumer, client_factory(producer), ConflictStrategy.SKIP)
    assert [c.path for c in result.skipped_conflicts] == ["src/services/user_service.py"]
    assert (consumer / "src/services/user_service.py").read_text() == "local edit\n"
    assert (consumer / "src/utils/validation.py").exists()


def test_force_overwrites_and_keeps_backup(repo_pair, client_factory):
    producer, consumer = repo_pair
    _make_typical_changes(producer)
    write(consumer, "src/services/user_service.py", "local edit\n")

    result = _sync(consumer, client_factory(producer), ConflictStrategy.FORCE)
    assert (consumer / "src/services/user_service.py").read_bytes() == (
        producer / "src/services/user_service.py").read_bytes()
    backup = result.backup_dir / "files" / "src" / "services" / "user_service.py"
    assert backup.read_text() == "local edit\n"
    assert len(result.overwritten_conflicts) == 1
    assert result.backup_dir.is_relative_to(consumer / ".git")


def test_additions_only_pull_keeps_a_transaction_manifest(repo_pair, client_factory):
    producer, consumer = repo_pair
    write(producer, "new.txt", "new\n")
    result = _sync(consumer, client_factory(producer))
    assert result.applied
    manifests = list((consumer / ".git" / "rca" / "backups").glob("*/manifest.json"))
    assert len(manifests) == 1
    journal = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert [(entry["path"], entry["kind"]) for entry in journal] == [("new.txt", "absent")]


def test_manifest_write_failure_rolls_back_pull(repo_pair, client_factory, monkeypatch):
    from pathlib import Path

    producer, consumer = repo_pair
    write(producer, "new.txt", "new\n")
    original = Path.write_text

    def fail_manifest(self, *args, **kwargs):
        if self.name == "manifest.json":
            raise OSError("manifest write failed")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_manifest)
    with pytest.raises(ApplyError, match="all changes rolled back"):
        _sync(consumer, client_factory(producer))
    assert not (consumer / "new.txt").exists()


def test_identical_local_change_is_not_a_conflict(repo_pair, client_factory):
    producer, consumer = repo_pair
    write(producer, "README.md", "# same\n")
    write(consumer, "README.md", "# same\n")
    result = _sync(consumer, client_factory(producer))
    assert result.applied == [] and len(result.up_to_date) == 1


def test_line_ending_normalisation_is_not_a_conflict(repo_pair, client_factory):
    producer, consumer = repo_pair
    git(consumer, "config", "core.autocrlf", "true")
    write(consumer, "README.md", "# demo\r\n")  # what a Windows checkout looks like
    write(producer, "README.md", "# demo\n# more\n")
    _sync(consumer, client_factory(producer))
    assert (consumer / "README.md").read_bytes() == b"# demo\n# more\n"


def test_file_replaced_by_directory_and_back(repo_pair, client_factory):
    producer, consumer = repo_pair
    (producer / "README.md").unlink()
    write(producer, "README.md/index.md", "now a directory\n")
    (producer / "src/legacy/old_service.py").unlink()
    (producer / "src/legacy").rmdir()
    write(producer, "src/legacy", "now a file\n")
    _sync(consumer, client_factory(producer))
    assert tree_snapshot(consumer) == tree_snapshot(producer)


def test_large_binary_transfer(repo_pair, client_factory):
    producer, consumer = repo_pair
    payload = os.urandom(12 * 1024 * 1024)
    write(producer, "big/blob.bin", payload)
    _sync(consumer, client_factory(producer))
    assert hashlib.sha256((consumer / "big/blob.bin").read_bytes()).digest() == hashlib.sha256(payload).digest()


class _FakeClient:
    """Serves a hand-crafted (possibly malicious) change set."""

    def __init__(self, change_set: ChangeSet) -> None:
        self.change_set = change_set

    def create_change_set(self, include_untracked: bool = True) -> ChangeSet:
        return self.change_set


def _crafted(path, data=b"pwned", operation=FileOperation.ADDED, mode="100644", **extra):
    return FileChange(
        path=path, operation=operation, mode=mode, size=len(data),
        sha256=hashlib.sha256(data).hexdigest(), oid="0" * 40,
        content=base64.b64encode(data).decode(), encoding="base64", **extra,
    )


def _change_set(*files):
    return ChangeSet.model_validate({
        "change_id": "malicious", "created_at": "2026-01-01T00:00:00Z",
        "repository": {"name": "my-app"}, "files": [f.model_dump() for f in files],
    })


@pytest.mark.parametrize("path", ["../escape.txt", "/tmp/abs.txt", ".git/hooks/post-checkout", "a/../../b"])
def test_path_traversal_is_rejected_before_any_write(repo_pair, path):
    _, consumer = repo_pair
    before = tree_snapshot(consumer)
    service = PullService(consumer, _FakeClient(_change_set(_crafted("ok.txt"), _crafted(path))))
    with pytest.raises(PathValidationError):
        service.prepare(service.fetch())
    assert tree_snapshot(consumer) == before
    assert not (consumer.parent / "escape.txt").exists()


def test_checksum_mismatch_is_rejected_before_any_write(repo_pair):
    _, consumer = repo_pair
    good = _crafted("ok.txt")
    bad = _crafted("bad.txt").model_copy(update={"content": base64.b64encode(b"tampered").decode()})
    service = PullService(consumer, _FakeClient(_change_set(good, bad)))
    with pytest.raises(ChecksumMismatchError):
        service.prepare(service.fetch())
    assert not (consumer / "ok.txt").exists()


def test_malicious_symlink_entry_is_rejected(repo_pair):
    _, consumer = repo_pair
    link = _crafted("innocent", data=b"../../../../etc", mode="120000")
    service = PullService(consumer, _FakeClient(_change_set(link)))
    with pytest.raises(SymlinkTraversalError):
        service.prepare(service.fetch())


def test_local_symlink_cannot_redirect_writes(repo_pair, tmp_path):
    if not can_symlink(tmp_path):
        pytest.skip("symlinks not available")
    _, consumer = repo_pair
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, consumer / "linkdir", target_is_directory=True)
    service = PullService(consumer, _FakeClient(_change_set(_crafted("linkdir/evil.txt"))))
    with pytest.raises(SymlinkTraversalError):
        service.prepare(service.fetch())
    assert list(outside.iterdir()) == []


def test_symlinks_are_synchronised(repo_pair, client_factory, tmp_path):
    if not can_symlink(tmp_path):
        pytest.skip("symlinks not available")
    producer, consumer = repo_pair
    os.symlink("docs/guide.txt", producer / "guide-link")
    _sync(consumer, client_factory(producer))
    assert os.readlink(consumer / "guide-link") == "docs/guide.txt"


@pytest.mark.parametrize("failure", [OSError("disk full (simulated)"), KeyboardInterrupt()])
def test_failure_mid_batch_rolls_back_everything(repo_pair, client_factory, monkeypatch, failure):
    producer, consumer = repo_pair
    _make_typical_changes(producer)
    before = tree_snapshot(consumer)
    before_status = _status(consumer)

    original = FileApplier._commit_write
    calls = {"n": 0}

    def flaky(self, staged, target):
        calls["n"] += 1
        if calls["n"] == 3:
            raise failure
        original(self, staged, target)

    monkeypatch.setattr(FileApplier, "_commit_write", flaky)
    expected = KeyboardInterrupt if isinstance(failure, KeyboardInterrupt) else ApplyError
    with pytest.raises(expected):
        _sync(consumer, client_factory(producer))

    assert tree_snapshot(consumer) == before
    assert _status(consumer) == before_status
    assert not (consumer / "assets").exists()  # directories created by the batch are removed


def test_authentication_failure(repo_pair, client_factory):
    producer, _ = repo_pair
    with pytest.raises(AuthenticationError):
        client_factory(producer, token="wrong-token-123456789").status()


def test_producer_unavailable():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with HttpClient(f"http://127.0.0.1:{port}", "t", timeout=2) as client:
        with pytest.raises(ServerUnavailableError):
            client.health()
