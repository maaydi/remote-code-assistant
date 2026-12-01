"""Server application service: snapshots and a small TTL cache of change sets."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from pathlib import Path

from remote_code_assistant.domain.enums import FileOperation
from remote_code_assistant.domain.models import (
    ChangeDiff,
    ChangeSet,
    ChangeSetRequest,
    ChangeSummary,
    DetailedStatus,
    FileDiff,
    StatusGroup,
)
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.sync.diff import clean_selector, unified_diff, within
from remote_code_assistant.sync.inspector import StatusEntry, parse_porcelain_v1_z
from remote_code_assistant.sync.snapshot import SnapshotBuilder

MAX_DIFF_CHARS = 1024 * 1024  # a diff response stops adding files once it passes this size


class SnapshotService:
    def __init__(
        self,
        root: Path,
        *,
        max_file_bytes: int,
        max_total_bytes: int,
        cache_ttl_seconds: float = 600,
        cache_size: int = 5,
    ) -> None:
        self.root = root
        self.builder = SnapshotBuilder(
            root, max_file_bytes=max_file_bytes, max_total_bytes=max_total_bytes
        )
        self._ttl = cache_ttl_seconds
        self._cache_size = cache_size
        self._cache: OrderedDict[str, tuple[float, ChangeSet]] = OrderedDict()
        # Serialises snapshots: concurrent Git inspections add no value and
        # would only multiply I/O on the test machine.
        self._lock = threading.Lock()

    def status(self, include_untracked: bool = True) -> ChangeSummary:
        with self._lock:
            return self.builder.build(include_untracked).to_summary()

    def detailed_status(self, include_untracked: bool = True) -> DetailedStatus:
        with self._lock:
            snapshot, state = self.builder.build_with_state(include_untracked)
        entries_by_path: dict[str, list[StatusEntry]] = {}
        for entry in parse_porcelain_v1_z(state.status):
            for path in (entry.path, entry.orig_path):
                if path:
                    entries_by_path.setdefault(path, []).append(entry)
        groups: dict[StatusGroup, list[str]] = {
            "staged": [], "unstaged": [], "untracked": [], "renamed": [], "deleted": [],
        }
        for change in snapshot.files:
            matching = [
                entry for path in {change.path, change.old_path} if path
                for entry in entries_by_path.get(path, ())
            ]
            if any(not entry.is_untracked and entry.index != " " for entry in matching):
                groups["staged"].append(change.path)
            if any(not entry.is_untracked and entry.worktree != " " for entry in matching):
                groups["unstaged"].append(change.path)
            if any(entry.is_untracked for entry in matching):
                groups["untracked"].append(change.path)
            if change.operation is FileOperation.RENAMED:
                groups["renamed"].append(change.path)
            if change.operation is FileOperation.DELETED:
                groups["deleted"].append(change.path)
        return DetailedStatus(summary=snapshot.to_summary(), groups=groups)

    def create_change_set(self, request: ChangeSetRequest) -> ChangeSet:
        with self._lock:
            change_set = self.builder.build(request.include_untracked)
            self._evict()
            self._cache[change_set.change_id] = (time.monotonic() + self._ttl, change_set)
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)
            return change_set

    def get_change_set(self, change_id: str) -> ChangeSet | None:
        with self._lock:
            self._evict()
            entry = self._cache.get(change_id)
            return entry[1] if entry else None

    def change_diff(self, change_id: str, path: str | None = None) -> ChangeDiff | None:
        """What a cached snapshot changed relative to HEAD, as unified diffs; None if the snapshot is gone.

        ``path`` selects one file or a directory *within the snapshot*; it is only compared with the
        snapshot's own paths and never resolved on disk.
        """
        change_set = self.get_change_set(change_id)
        if change_set is None:
            return None
        wanted = clean_selector(path)
        files: list[FileDiff] = []
        size = 0
        truncated = False
        for change in change_set.files:
            if wanted and not any(within(p, wanted) for p in (change.path, change.old_path) if p):
                continue
            old = gitcmd.read_blob(self.root, change.base_oid) if change.base_oid else None
            new = change.decoded_content() if change.operation.has_content else None
            binary, text = unified_diff(change.old_path or change.path, change.path, old, new)
            size += len(text)
            if size > MAX_DIFF_CHARS and files:
                truncated = True
                break
            files.append(FileDiff(
                path=change.path, operation=change.operation, old_path=change.old_path, binary=binary, diff=text,
            ))
        return ChangeDiff(change_id=change_set.change_id, files=files, truncated=truncated)

    def _evict(self) -> None:
        now = time.monotonic()
        for key in [k for k, (expires, _) in self._cache.items() if expires < now]:
            del self._cache[key]
