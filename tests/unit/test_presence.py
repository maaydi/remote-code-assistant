from conftest import git, write

from remote_code_assistant.domain.enums import FileOperation
from remote_code_assistant.domain.models import FileChangeSummary
from remote_code_assistant.sync.presence import Presence, local_presence


def oid(repo, rel):
    return git(repo, "hash-object", rel).strip()


def change(op, path, *, old_path=None, new=None, base=None):
    extra = {} if op is FileOperation.DELETED else {"mode": "100644", "size": 1, "sha256": "0" * 64, "oid": new}
    return FileChangeSummary(path=path, operation=op, old_path=old_path, base_oid=base, **extra)


def states(root, *changes):
    return [presence for _, presence in local_presence(root, list(changes))]


def test_modified_is_missing_when_local_is_pristine_in_sync_when_identical_and_differs_when_edited(repo):
    base = oid(repo, "README.md")
    write(repo, "remote.txt", "remote version\n")
    new = oid(repo, "remote.txt")
    modified = change(FileOperation.MODIFIED, "README.md", new=new, base=base)
    assert states(repo, modified) == [Presence.MISSING]
    write(repo, "README.md", "remote version\n")
    assert states(repo, modified) == [Presence.IN_SYNC]
    write(repo, "README.md", "something else\n")
    assert states(repo, modified) == [Presence.DIFFERS]
    (repo / "README.md").unlink()
    assert states(repo, modified) == [Presence.DIFFERS]  # deleted locally but modified remotely


def test_added_is_missing_in_sync_or_differs(repo):
    write(repo, "remote.txt", "added\n")
    added = change(FileOperation.ADDED, "brand-new.txt", new=oid(repo, "remote.txt"))
    assert states(repo, added) == [Presence.MISSING]
    write(repo, "brand-new.txt", "added\n")
    assert states(repo, added) == [Presence.IN_SYNC]
    write(repo, "brand-new.txt", "other\n")
    assert states(repo, added) == [Presence.DIFFERS]


def test_deleted_is_in_sync_once_gone_and_differs_when_edited_locally(repo):
    deleted = change(FileOperation.DELETED, "src/legacy/old_service.py", base=oid(repo, "src/legacy/old_service.py"))
    assert states(repo, deleted) == [Presence.MISSING]
    write(repo, "src/legacy/old_service.py", "edited\n")
    assert states(repo, deleted) == [Presence.DIFFERS]
    (repo / "src/legacy/old_service.py").unlink()
    assert states(repo, deleted) == [Presence.IN_SYNC]


def test_rename_needs_the_new_file_and_the_old_one_gone(repo):
    base = oid(repo, "src/api/old_route.py")
    renamed = change(FileOperation.RENAMED, "src/api/new_route.py", old_path="src/api/old_route.py", new=base, base=base)
    assert states(repo, renamed) == [Presence.MISSING]
    write(repo, "src/api/new_route.py", "ROUTE = '/old'\n")
    assert states(repo, renamed) == [Presence.MISSING]  # new file is there, old one still exists
    (repo / "src/api/old_route.py").unlink()
    assert states(repo, renamed) == [Presence.IN_SYNC]
    write(repo, "src/api/new_route.py", "different\n")
    assert states(repo, renamed) == [Presence.DIFFERS]


def test_a_directory_where_a_file_should_be_differs(repo):
    write(repo, "remote.txt", "x\n")
    added = change(FileOperation.ADDED, "docs", new=oid(repo, "remote.txt"))
    assert states(repo, added) == [Presence.DIFFERS]
