"""``/undo``: put the local working tree back as it was before the last pull.

Every pull journals what it replaced under ``<git-dir>/rca/backups`` (see :mod:`sync.applier`). Undoing is
applying the inverse of that journal through the same transactional applier, so it is all-or-nothing and keeps
its own backup of anything it overwrites. A file the user changed after the pull is not touched unless forced.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from remote_code_assistant.domain.enums import MODE_SYMLINK
from remote_code_assistant.domain.exceptions import ApplyError, ConflictError
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.security.path_validator import safe_join
from remote_code_assistant.sync.applier import (
    MANIFEST_FILE,
    META_FILE,
    UNDONE_FILE,
    FileApplier,
    backup_base,
)
from remote_code_assistant.sync.conflicts import Action, Conflict, DeleteAction, WriteAction

KIND_PULL = "pull"
KIND_UNDO = "undo"


@dataclass(frozen=True)
class UndoItem:
    path: str
    action: Action  # what restores the path
    added_by_pull: bool  # True: the pull created the file, so undoing removes it
    drift: str | None = None  # set when the file no longer holds what the pull wrote


@dataclass
class UndoPlan:
    transaction: Path
    created_at: str
    label: str
    items: list[UndoItem] = field(default_factory=list)
    already_original: list[str] = field(default_factory=list)

    @property
    def drifted(self) -> list[UndoItem]:
        return [item for item in self.items if item.drift]


@dataclass
class UndoResult:
    restored: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    backup_dir: Path | None = None
    warnings: list[str] = field(default_factory=list)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _current(root: Path, rel: str) -> tuple[str, str | None]:
    """``("absent" | "file" | "other", sha256 of the content or link text)`` of a working-tree path."""
    target = safe_join(root, rel)
    try:
        st = os.lstat(target)
    except (FileNotFoundError, NotADirectoryError):
        return "absent", None
    if stat.S_ISLNK(st.st_mode):
        return "file", _sha256(os.fsencode(os.readlink(target)))
    if stat.S_ISREG(st.st_mode):
        return "file", _sha256(target.read_bytes())
    return "other", None


class UndoService:
    def __init__(self, project: Path) -> None:
        self.root = gitcmd.repo_root(project)

    def plan(self) -> UndoPlan | None:
        """What undoing the most recent pull that is not undone yet would do; None when there is none."""
        transaction = self._latest_pull()
        if transaction is None:
            return None
        meta = json.loads((transaction / META_FILE).read_text(encoding="utf-8"))
        try:
            entries = json.loads((transaction / MANIFEST_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ApplyError(f"the record of the last pull is unreadable ({exc}); nothing can be undone") from exc
        plan = UndoPlan(transaction, str(meta.get("created_at", "")), str(meta.get("label", "")))
        # A path can appear twice (deleted, then written back): its first entry is the original state and its
        # last entry says what the pull left behind.
        first: dict[str, dict[str, Any]] = {}
        last: dict[str, dict[str, Any]] = {}
        for entry in entries:
            first.setdefault(entry["path"], entry)
            last[entry["path"]] = entry
        for rel, original in sorted(first.items()):
            item = self._item(transaction, rel, original, last[rel].get("written_sha256"))
            if item is None:
                plan.already_original.append(rel)
            else:
                plan.items.append(item)
        return plan

    def apply(self, plan: UndoPlan, *, force: bool = False) -> UndoResult:
        drifted = plan.drifted
        if drifted and not force:
            raise ConflictError([Conflict(item.path, item.drift or "") for item in drifted])
        result = UndoResult()
        if plan.items:
            applier = FileApplier(self.root, backup_base(self.root))
            outcome = applier.apply([item.action for item in plan.items], plan.label or "undo", kind=KIND_UNDO)
            result.backup_dir = outcome.backup_dir
            result.warnings.extend(outcome.warnings)
            result.removed = [i.path for i in plan.items if i.added_by_pull]
            result.restored = [i.path for i in plan.items if not i.added_by_pull]
        try:
            (plan.transaction / UNDONE_FILE).write_text("", encoding="utf-8")
        except OSError as exc:
            result.warnings.append(f"could not mark the pull as undone ({exc}); /undo may offer it again")
        return result

    # ------------------------------------------------------------- internals
    def _latest_pull(self) -> Path | None:
        backups = backup_base(self.root) / "backups"
        if not backups.is_dir():
            return None
        for transaction in sorted((p for p in backups.iterdir() if p.is_dir()), reverse=True):
            if (transaction / UNDONE_FILE).exists() or not (transaction / META_FILE).is_file():
                continue  # undone already, or written by a release that did not journal what it left behind
            try:
                kind = json.loads((transaction / META_FILE).read_text(encoding="utf-8")).get("kind")
            except (OSError, ValueError):
                continue
            if kind == KIND_PULL:
                return transaction
        return None

    def _item(self, transaction: Path, rel: str, original: dict[str, Any], written: str | None) -> UndoItem | None:
        kind = original["kind"]
        state, sha = _current(self.root, rel)
        action: Action
        if kind == "absent":
            action = DeleteAction(rel)
            if state == "absent":
                return None
        elif kind == "symlink":
            data = os.fsencode(original["link_target"])
            action = WriteAction(rel, data, MODE_SYMLINK, _sha256(data))
        else:
            backup = transaction.joinpath("files", *rel.split("/"))
            if not backup.is_file():
                raise ApplyError(f"{rel}: the backup of the original file is missing; nothing was changed")
            data = backup.read_bytes()
            mode = gitcmd.worktree_mode(os.lstat(backup))
            action = WriteAction(rel, data, mode, _sha256(data))
        if isinstance(action, WriteAction) and state == "file" and sha == action.sha256:
            return None  # already holds the original content
        drift = None
        if state == "other":
            drift = "a directory or special file is in the way"
        elif written is None and state != "absent":
            drift = "recreated since the pull"
        elif written is not None and state == "absent":
            drift = "deleted since the pull"
        elif written is not None and sha != written:
            drift = "modified since the pull"
        return UndoItem(rel, action, kind == "absent", drift)
