"""Server application service: snapshots and a small TTL cache of change sets."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from pathlib import Path

from remote_code_assistant.domain.models import ChangeSet, ChangeSetRequest, ChangeSummary
from remote_code_assistant.sync.snapshot import SnapshotBuilder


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

    def _evict(self) -> None:
        now = time.monotonic()
        for key in [k for k, (expires, _) in self._cache.items() if expires < now]:
            del self._cache[key]
