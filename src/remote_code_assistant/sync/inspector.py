"""Read-only inspection of the server's Git working tree."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from remote_code_assistant.git import cmd as gitcmd


@dataclass(frozen=True)
class StatusEntry:
    index: str
    worktree: str
    path: str
    orig_path: str | None = None

    @property
    def code(self) -> str:
        return self.index + self.worktree

    @property
    def is_untracked(self) -> bool:
        return self.code == "??"

    @property
    def is_ignored(self) -> bool:
        return self.code == "!!"

    @property
    def is_rename(self) -> bool:
        return self.orig_path is not None and "R" in self.code

    @property
    def is_copy(self) -> bool:
        return self.orig_path is not None and "C" in self.code


def _decode(raw: bytes) -> str:
    # surrogateescape keeps undecodable names round-trippable; the snapshot
    # builder rejects them explicitly instead of crashing.
    return raw.decode("utf-8", "surrogateescape")


def parse_porcelain_v1_z(data: bytes) -> list[StatusEntry]:
    """Parse ``git status --porcelain=v1 -z`` output.

    Records are ``XY<space>PATH`` separated by NUL. For renames/copies the
    record is followed by an extra NUL-terminated record holding the source
    path. Paths are never quoted in -z mode, so no whitespace splitting is
    needed or performed.
    """
    records = data.split(b"\0")
    entries: list[StatusEntry] = []
    i = 0
    while i < len(records):
        record = records[i]
        i += 1
        if not record:
            continue
        if len(record) < 4 or record[2:3] != b" ":
            raise ValueError(f"malformed porcelain record: {record!r}")
        x, y = chr(record[0]), chr(record[1])
        path = _decode(record[3:])
        orig = None
        if x in "RC" or y in "RC":
            if i >= len(records) or not records[i]:
                raise ValueError(f"rename/copy record without source path: {record!r}")
            orig = _decode(records[i])
            i += 1
        entries.append(StatusEntry(x, y, path, orig))
    return entries


@dataclass(frozen=True)
class RepoState:
    """Cheap fingerprint of the repository used to detect concurrent changes."""

    head: str | None
    status: bytes


class GitInspector:
    def __init__(self, root: Path) -> None:
        self.root = root

    def status_raw(self, include_untracked: bool = True) -> bytes:
        return gitcmd.run_git(
            self.root,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=" + ("all" if include_untracked else "no"),
            "--ignore-submodules=none",
        )

    def state(self, include_untracked: bool = True) -> RepoState:
        return RepoState(gitcmd.head_commit(self.root), self.status_raw(include_untracked))

    def head_tree(self) -> dict[str, gitcmd.TreeEntry]:
        return gitcmd.head_tree(self.root)

    def branch(self) -> str | None:
        return gitcmd.current_branch(self.root)
