"""Does the local working tree already contain what the server has? Read-only, no content transfer.

Used by ``/status`` to label each remote change. It compares Git blob ids (computed locally with
Git's filters, so line endings do not cause false differences), the same rule ``/pull`` applies.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from remote_code_assistant.domain.enums import FileOperation
from remote_code_assistant.domain.models import FileChangeSummary
from remote_code_assistant.sync.conflicts import LocalState, read_local_states


class Presence(StrEnum):
    IN_SYNC = "in sync"
    MISSING = "missing locally"  # a pull would apply it cleanly
    DIFFERS = "differs locally"  # local content is different: a pull would report a conflict


def _identical(change: FileChangeSummary, local: LocalState) -> bool:
    return local.exists and not local.is_dir and local.oid == change.oid and local.mode in (None, change.mode)


def _classify(change: FileChangeSummary, states: dict[str, LocalState]) -> Presence:
    here = states[change.path]
    op = change.operation
    if op is FileOperation.DELETED:
        if not here.exists or here.is_dir:
            return Presence.IN_SYNC
        return Presence.MISSING if here.oid == change.base_oid else Presence.DIFFERS
    if op is FileOperation.RENAMED:
        old = states[change.old_path or ""]
        if _identical(change, here):
            if not old.exists or old.is_dir:
                return Presence.IN_SYNC
            return Presence.MISSING if old.oid == change.base_oid else Presence.DIFFERS
        return Presence.MISSING if not here.exists else Presence.DIFFERS
    if _identical(change, here):
        return Presence.IN_SYNC
    if op is FileOperation.MODIFIED:
        pristine = here.exists and not here.is_dir and here.oid == change.base_oid
        return Presence.MISSING if pristine else Presence.DIFFERS
    return Presence.MISSING if not here.exists else Presence.DIFFERS  # added / copied


def local_presence(root: Path, changes: list[FileChangeSummary]) -> list[tuple[FileChangeSummary, Presence]]:
    paths = [p for change in changes for p in (change.path, change.old_path) if p]
    states = read_local_states(root, paths)
    return [(change, _classify(change, states)) for change in changes]
