"""Decides, per incoming change, whether it is safe to apply on the local tree.

The server sends, for every file, the Git blob id it had at HEAD
(``base_oid``) and the blob id of the new content (``oid``). The client
computes the blob id of its local file *with Git filters applied* so that
line-ending differences between machines do not produce false conflicts:

* local == base  -> local file is pristine, safe to replace/delete
* local == new   -> already synchronised, nothing to do
* anything else  -> local modifications would be lost: conflict
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

from remote_code_assistant.domain.enums import FileOperation
from remote_code_assistant.domain.models import FileChange
from remote_code_assistant.git import cmd as gitcmd

IS_WINDOWS = os.name == "nt"
DIRECTORY_CONFLICT = "a directory exists locally at this path"


@dataclass(frozen=True)
class WriteAction:
    path: str
    data: bytes
    mode: str
    sha256: str


@dataclass(frozen=True)
class DeleteAction:
    path: str


Action = WriteAction | DeleteAction


@dataclass(frozen=True)
class LocalState:
    exists: bool = False
    is_dir: bool = False
    oid: str | None = None
    mode: str | None = None  # None when the platform cannot tell (Windows)


@dataclass(frozen=True)
class Conflict:
    path: str
    reason: str
    forceable: bool = True


@dataclass
class Evaluation:
    """Outcome of checking one :class:`FileChange` against the local tree."""

    change: FileChange
    actions: list[Action] = field(default_factory=list)
    forced_actions: list[Action] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)

    @property
    def up_to_date(self) -> bool:
        return not self.actions and not self.conflicts


def read_local_states(root: Path, paths: list[str]) -> dict[str, LocalState]:
    states: dict[str, LocalState] = {}
    regular: list[str] = []
    for rel in dict.fromkeys(paths):
        full = root / rel
        try:
            st = os.lstat(full)
        except (FileNotFoundError, NotADirectoryError):
            states[rel] = LocalState()
            continue
        if stat.S_ISDIR(st.st_mode):
            states[rel] = LocalState(exists=True, is_dir=True)
        elif stat.S_ISLNK(st.st_mode) or stat.S_ISREG(st.st_mode):
            regular.append(rel)
        else:
            states[rel] = LocalState(exists=True, is_dir=True)  # device/fifo: never touch
    oids = gitcmd.hash_worktree_files(root, regular)
    for rel in regular:
        st = os.lstat(root / rel)
        mode = None if IS_WINDOWS and not stat.S_ISLNK(st.st_mode) else gitcmd.worktree_mode(st)
        states[rel] = LocalState(exists=True, oid=oids[rel], mode=mode)
    return states


class ConflictDetector:
    def __init__(self, root: Path) -> None:
        self.root = root

    def evaluate(self, changes: list[tuple[FileChange, bytes | None]]) -> list[Evaluation]:
        paths: list[str] = []
        for change, _ in changes:
            paths.append(change.path)
            if change.old_path:
                paths.append(change.old_path)
        states = read_local_states(self.root, paths)
        evaluations = [self._evaluate(change, data, states) for change, data in changes]
        self._resolve_directories_emptied_by_batch(evaluations)
        return evaluations

    def _resolve_directories_emptied_by_batch(self, evaluations: list[Evaluation]) -> None:
        """A file may replace a local directory if the batch deletes everything inside it."""
        deleted = {a.path for ev in evaluations for a in ev.actions if isinstance(a, DeleteAction)}
        for ev in evaluations:
            for conflict in [c for c in ev.conflicts if c.reason == DIRECTORY_CONFLICT]:
                directory = self.root / conflict.path
                contents = {
                    (Path(dirpath) / name).relative_to(self.root).as_posix()
                    for dirpath, _dirs, files in os.walk(directory)
                    for name in files
                }
                if contents and contents <= deleted:
                    ev.conflicts.remove(conflict)
                    ev.actions.extend(a for a in ev.forced_actions if a.path == conflict.path)

    def _evaluate(self, change: FileChange, data: bytes | None, states: dict[str, LocalState]) -> Evaluation:
        ev = Evaluation(change)
        op = change.operation
        if op is FileOperation.DELETED:
            self._check_delete(ev, change.path, change.base_oid, states[change.path])
            return ev

        assert data is not None and change.mode and change.sha256
        write = WriteAction(change.path, data, change.mode, change.sha256)
        if op is FileOperation.RENAMED:
            old = change.old_path or ""
            self._check_delete(ev, old, change.base_oid, states[old])
            if old != change.path and os.path.normcase(old) == os.path.normcase(change.path):
                # Case-only rename on a case-insensitive filesystem: both names are
                # the same file, so the write must follow the delete unconditionally.
                ev.actions.append(write)
                ev.forced_actions.append(write)
                return ev
            expected = None
        elif op is FileOperation.MODIFIED:
            expected = change.base_oid
        else:  # ADDED, COPIED
            expected = None
        self._check_write(ev, write, change, expected, states[change.path])
        return ev

    @staticmethod
    def _check_write(ev: Evaluation, write: WriteAction, change: FileChange,
                     expected: str | None, local: LocalState) -> None:
        if local.is_dir:
            ev.forced_actions.append(write)  # only used if the batch empties the directory
            ev.conflicts.append(Conflict(write.path, DIRECTORY_CONFLICT, False))
            return
        if local.exists and local.oid == change.oid and local.mode in (None, change.mode):
            return  # already identical
        ev.forced_actions.append(write)
        if (not local.exists and expected is None) or (local.exists and local.oid == expected):
            ev.actions.append(write)
        elif not local.exists:
            ev.conflicts.append(Conflict(write.path, "file was deleted locally but modified on the server"))
        elif expected is None:
            ev.conflicts.append(Conflict(write.path, "file already exists locally with different content"))
        else:
            ev.conflicts.append(Conflict(write.path, "local file has modifications that would be overwritten"))

    @staticmethod
    def _check_delete(ev: Evaluation, path: str, expected: str | None, local: LocalState) -> None:
        if not local.exists or local.is_dir:
            return  # already absent as a file
        action = DeleteAction(path)
        ev.forced_actions.append(action)
        if local.oid == expected:
            ev.actions.append(action)
        else:
            ev.conflicts.append(Conflict(path, "local file has modifications that would be lost by deletion"))
