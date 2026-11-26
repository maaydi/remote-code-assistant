import base64
import os
import sys

import pytest
from conftest import can_symlink, commit_all, git, write

from remote_code_assistant.domain.enums import FileOperation
from remote_code_assistant.domain.exceptions import ChangeSetTooLargeError, ConcurrentModificationError
from remote_code_assistant.sync.snapshot import SnapshotBuilder


def _by_path(change_set):
    return {f.path: f for f in change_set.files}


def _content(change):
    return base64.b64decode(change.content)


def test_clean_repository_has_no_changes(repo):
    assert SnapshotBuilder(repo).build().files == []


def test_detects_modified_added_untracked_and_deleted(repo):
    write(repo, "src/services/user_service.py", "def user():\n    return 2\n")
    write(repo, "src/utils/validation.py", "VALID = 1\n")
    git(repo, "add", "src/utils/validation.py")
    write(repo, "notes/untracked file.txt", "draft\n")
    (repo / "src/legacy/old_service.py").unlink()

    files = _by_path(SnapshotBuilder(repo).build())
    assert {p: f.operation for p, f in files.items()} == {
        "src/services/user_service.py": FileOperation.MODIFIED,
        "src/utils/validation.py": FileOperation.ADDED,
        "notes/untracked file.txt": FileOperation.ADDED,
        "src/legacy/old_service.py": FileOperation.DELETED,
    }
    modified = files["src/services/user_service.py"]
    assert _content(modified) == b"def user():\n    return 2\n"
    assert modified.base_oid == git(repo, "rev-parse", "HEAD:src/services/user_service.py").strip()
    assert modified.oid == git(repo, "hash-object", "src/services/user_service.py").strip()
    assert files["src/legacy/old_service.py"].content is None


def test_untracked_files_can_be_excluded(repo):
    write(repo, "untracked.txt", "x")
    assert SnapshotBuilder(repo).build(include_untracked=False).files == []


def test_staged_rename_with_modification(repo):
    git(repo, "mv", "src/api/old_route.py", "src/api/new route.py")
    write(repo, "src/api/new route.py", "ROUTE = '/new'\n")
    (change,) = SnapshotBuilder(repo).build().files
    assert change.operation is FileOperation.RENAMED
    assert change.old_path == "src/api/old_route.py"
    assert change.path == "src/api/new route.py"
    assert change.base_oid == git(repo, "rev-parse", "HEAD:src/api/old_route.py").strip()
    assert _content(change) == b"ROUTE = '/new'\n"


def test_unstaged_move_is_reported_as_rename(repo):
    os.replace(repo / "docs/guide.txt", repo / "docs/manual.txt")
    (change,) = SnapshotBuilder(repo).build().files
    assert (change.operation, change.old_path, change.path) == (
        FileOperation.RENAMED, "docs/guide.txt", "docs/manual.txt")


def test_staged_only_change_in_otherwise_clean_tree(repo):
    write(repo, "README.md", "# staged\n")
    git(repo, "add", "README.md")
    (change,) = SnapshotBuilder(repo).build().files
    assert change.operation is FileOperation.MODIFIED
    assert _content(change) == b"# staged\n"


def test_staged_and_unstaged_changes_to_same_file_send_worktree_content(repo):
    write(repo, "README.md", "# v1\n")
    git(repo, "add", "README.md")
    write(repo, "README.md", "# v2\n")
    (change,) = SnapshotBuilder(repo).build().files
    assert _content(change) == b"# v2\n"


def test_file_modified_then_restored_is_not_transmitted(repo):
    write(repo, "README.md", "# changed\n")
    git(repo, "add", "README.md")
    write(repo, "README.md", "# demo\n")  # back to HEAD content, index still differs
    assert SnapshotBuilder(repo).build().files == []


def test_added_then_removed_from_worktree_is_ignored(repo):
    write(repo, "temp.txt", "tmp")
    git(repo, "add", "temp.txt")
    (repo / "temp.txt").unlink()
    assert SnapshotBuilder(repo).build().files == []


def test_binary_empty_unicode_and_spaces(repo):
    binary = bytes(range(256)) * 10
    write(repo, "assets/logo.bin", binary)
    write(repo, "empty.txt", b"")
    write(repo, "dir with space/naïve ✓ file.md", "unicode\n")
    files = _by_path(SnapshotBuilder(repo).build())
    assert _content(files["assets/logo.bin"]) == binary
    empty = files["empty.txt"]
    assert (empty.size, empty.content, empty.operation) == (0, "", FileOperation.ADDED)
    assert "dir with space/naïve ✓ file.md" in files


def test_empty_file_vs_deleted_file(repo):
    write(repo, "README.md", b"")
    (repo / "docs/guide.txt").unlink()
    files = _by_path(SnapshotBuilder(repo).build())
    assert files["README.md"].operation is FileOperation.MODIFIED and files["README.md"].size == 0
    assert files["docs/guide.txt"].operation is FileOperation.DELETED


@pytest.mark.skipif(sys.platform == "win32", reason="no executable bit on Windows")
def test_executable_mode_change_is_detected(repo):
    os.chmod(repo / "README.md", 0o755)
    (change,) = SnapshotBuilder(repo).build().files
    assert change.mode == "100755" and change.oid == change.base_oid


def test_works_on_unborn_branch(tmp_path):
    from conftest import init_repo

    root = init_repo(tmp_path / "fresh")
    write(root, "a.txt", "a")
    (change,) = SnapshotBuilder(root).build().files
    assert change.operation is FileOperation.ADDED


def test_symlink_escaping_repository_is_not_followed(repo, tmp_path):
    if not can_symlink(tmp_path):
        pytest.skip("symlinks not available")
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP SECRET")
    os.symlink(secret, repo / "leak")
    os.symlink("docs/guide.txt", repo / "ok-link")
    change_set = SnapshotBuilder(repo).build()
    files = _by_path(change_set)
    assert "leak" not in files
    assert any(s.path == "leak" and "outside" in s.reason for s in change_set.skipped)
    assert files["ok-link"].mode == "120000" and _content(files["ok-link"]) == b"docs/guide.txt"


def test_files_above_size_limit_are_skipped_and_total_limit_enforced(repo):
    write(repo, "big.bin", b"x" * 2048)
    write(repo, "small.txt", "s")
    change_set = SnapshotBuilder(repo, max_file_bytes=1024).build()
    assert [f.path for f in change_set.files] == ["small.txt"]
    assert change_set.skipped[0].path == "big.bin"
    with pytest.raises(ChangeSetTooLargeError):
        SnapshotBuilder(repo, max_total_bytes=1000).build()


def test_concurrent_modification_triggers_retry(repo, monkeypatch):
    write(repo, "README.md", "# v1\n")
    original = SnapshotBuilder._read
    calls = {"n": 0}

    def racing_read(self, rel, tree):
        calls["n"] += 1
        result = original(self, rel, tree)
        if calls["n"] == 1:
            write(repo, "README.md", "# v2 written during snapshot\n")
        return result

    monkeypatch.setattr(SnapshotBuilder, "_read", racing_read)
    (change,) = SnapshotBuilder(repo, retry_delay=0).build().files
    assert _content(change) == b"# v2 written during snapshot\n"


def test_persistent_concurrent_modification_is_reported(repo, monkeypatch):
    original = SnapshotBuilder._read
    counter = {"n": 0}

    def always_racing(self, rel, tree):
        result = original(self, rel, tree)
        counter["n"] += 1
        write(repo, "README.md", f"# change {counter['n']}\n")
        return result

    write(repo, "README.md", "# start\n")
    monkeypatch.setattr(SnapshotBuilder, "_read", always_racing)
    with pytest.raises(ConcurrentModificationError):
        SnapshotBuilder(repo, max_attempts=3, retry_delay=0).build()


def test_head_change_during_snapshot_is_detected(repo, monkeypatch):
    write(repo, "README.md", "# changed\n")
    original = SnapshotBuilder._read
    done = {"committed": False}

    def committing_read(self, rel, tree):
        result = original(self, rel, tree)
        if not done["committed"]:
            done["committed"] = True
            commit_all(repo, "concurrent commit")
            write(repo, "README.md", "# after commit\n")
        return result

    monkeypatch.setattr(SnapshotBuilder, "_read", committing_read)
    change_set = SnapshotBuilder(repo, retry_delay=0).build()
    assert change_set.repository.head == git(repo, "rev-parse", "HEAD").strip()
    assert _content(change_set.files[0]) == b"# after commit\n"
