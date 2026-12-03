"""Transactional application of file actions with backup and full rollback."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import stat
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from remote_code_assistant.domain.enums import MODE_EXECUTABLE, MODE_SYMLINK
from remote_code_assistant.domain.exceptions import ApplyError, ChecksumMismatchError, RollbackError
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.security.path_validator import safe_join, validate_symlink_target
from remote_code_assistant.sync.conflicts import Action, DeleteAction, WriteAction

log = logging.getLogger(__name__)
IS_WINDOWS = os.name == "nt"
KEEP_BACKUPS = 10
BACKUP_DIR_NAME = "rca"  # backups live in <git-dir>/rca/backups


def backup_base(root: Path) -> Path:
    """Directory that receives the transactional backups of ``root`` (never inside the working tree)."""
    return gitcmd.git_dir(root) / BACKUP_DIR_NAME


@dataclass
class _JournalEntry:
    path: str
    kind: str  # state before the batch: "absent" | "file" | "symlink"
    backup: str | None = None
    link_target: str | None = None
    # SHA-256 of what the batch left at the path (None: it deleted it). Lets /undo tell whether the user
    # changed the file since.
    written_sha256: str | None = None


META_FILE = "meta.json"  # present in every transaction written since 3.1: {"kind", "label", "created_at"}
MANIFEST_FILE = "manifest.json"
UNDONE_FILE = "undone"  # marker: /undo already restored this transaction
COMMITTED_FILE = "committed"  # marker: /commit already committed this pull; holds the commit id


@dataclass
class ApplyResult:
    written: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    backup_dir: Path | None = None
    transaction_dir: Path | None = None
    warnings: list[str] = field(default_factory=list)


class FileApplier:
    """Applies a batch of actions atomically from the user's point of view.

    1. Every new content is written to a staging area on the same filesystem
       and its checksum re-verified *before* the working tree is touched.
    2. Before mutating a path its original state is saved (copy or "absent").
    3. Deletes run first (so a file can become a directory and vice versa),
       then writes are moved into place with ``os.replace``.
    4. Any failure triggers a rollback that restores every journaled path and
       removes directories created by the batch.
    """

    def __init__(self, root: Path, work_dir: Path) -> None:
        self.root = root.resolve()
        self.work_dir = work_dir

    def apply(self, actions: list[Action], label: str, kind: str = "pull") -> ApplyResult:
        created = datetime.now(UTC)
        stamp = created.strftime("%Y%m%dT%H%M%S%fZ")
        txn_dir = self.work_dir / "backups" / f"{stamp}-{label[:8]}"
        staging_dir = txn_dir / "staging"
        files_dir = txn_dir / "files"
        staging_dir.mkdir(parents=True)
        files_dir.mkdir()

        result = ApplyResult()
        journal: list[_JournalEntry] = []
        created_dirs: list[Path] = []
        try:
            deletes = sorted((a for a in actions if isinstance(a, DeleteAction)), key=lambda a: a.path)
            writes = sorted((a for a in actions if isinstance(a, WriteAction)), key=lambda a: a.path)
            staged = {w.path: self._stage(w, staging_dir / str(i)) for i, w in enumerate(writes)}

            for action in deletes:
                target = safe_join(self.root, action.path)
                journal.append(self._backup(action.path, target, files_dir))
                os.unlink(target)
                self._prune_empty_parents(target)
                result.deleted.append(action.path)

            for action in writes:
                target = safe_join(self.root, action.path)
                if target.is_dir() and not target.is_symlink():
                    raise ApplyError(f"{action.path}: a directory exists at the destination")
                entry = self._backup(action.path, target, files_dir)
                entry.written_sha256 = action.sha256
                journal.append(entry)
                self._make_parents(target, created_dirs)
                if action.mode == MODE_SYMLINK:
                    self._write_symlink(action, target, staged[action.path], result)
                else:
                    self._commit_write(staged[action.path], target)
                result.written.append(action.path)
            if journal:
                manifest = [e.__dict__ for e in journal]
                meta = {"kind": kind, "label": label, "created_at": created.isoformat()}
                (txn_dir / META_FILE).write_text(json.dumps(meta, indent=2), encoding="utf-8")
                (txn_dir / MANIFEST_FILE).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        except (Exception, KeyboardInterrupt) as exc:
            log.error("apply failed, rolling back: %s", exc)
            errors = self._rollback(journal, created_dirs)
            if errors:
                raise RollbackError(
                    f"apply failed ({exc}) and rollback was incomplete: {'; '.join(errors)}. "
                    f"Original files are preserved in {files_dir}"
                ) from exc
            shutil.rmtree(txn_dir, ignore_errors=True)
            if isinstance(exc, ApplyError | ChecksumMismatchError | KeyboardInterrupt):
                raise
            raise ApplyError(f"failed to apply the snapshot, all changes rolled back: {exc}") from exc

        shutil.rmtree(staging_dir, ignore_errors=True)
        if journal:
            result.transaction_dir = txn_dir
            if any(e.kind != "absent" for e in journal):
                result.backup_dir = txn_dir
        else:
            shutil.rmtree(txn_dir, ignore_errors=True)
        self._prune_old_backups()
        return result

    # ----------------------------------------------------------------- steps
    @staticmethod
    def _stage(action: WriteAction, staged: Path) -> Path:
        with open(staged, "wb") as fh:
            fh.write(action.data)
            fh.flush()
            os.fsync(fh.fileno())
        with open(staged, "rb") as fh:
            if hashlib.sha256(fh.read()).hexdigest() != action.sha256:
                raise ChecksumMismatchError(f"{action.path}: staged content checksum mismatch")
        if not IS_WINDOWS and action.mode != MODE_SYMLINK:
            os.chmod(staged, 0o755 if action.mode == MODE_EXECUTABLE else 0o644)
        return staged

    def _backup(self, rel: str, target: Path, files_dir: Path) -> _JournalEntry:
        try:
            st = os.lstat(target)
        except (FileNotFoundError, NotADirectoryError):
            return _JournalEntry(rel, "absent")
        if stat.S_ISLNK(st.st_mode):
            return _JournalEntry(rel, "symlink", link_target=os.readlink(target))
        if not stat.S_ISREG(st.st_mode):
            raise ApplyError(f"{rel}: refusing to replace a non-regular file")
        backup = files_dir.joinpath(*rel.split("/"))
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, backup)
        return _JournalEntry(rel, "file", backup=str(backup))

    def _make_parents(self, target: Path, created: list[Path]) -> None:
        missing: list[Path] = []
        parent = target.parent
        while not os.path.lexists(parent) and parent != self.root:
            missing.append(parent)
            parent = parent.parent
        for directory in reversed(missing):
            directory.mkdir()
            created.append(directory)

    def _commit_write(self, staged: Path, target: Path) -> None:
        os.replace(staged, target)

    def _write_symlink(self, action: WriteAction, target: Path, staged: Path, result: ApplyResult) -> None:
        link_target = action.data.decode("utf-8")
        validate_symlink_target(self.root, action.path, link_target)
        if os.path.lexists(target):
            os.unlink(target)
        try:
            os.symlink(link_target, target)
        except OSError:
            # Same fallback Git uses with core.symlinks=false (e.g. Windows without privilege).
            self._commit_write(staged, target)
            result.warnings.append(f"{action.path}: symlinks unsupported here, wrote link text as a file")

    def _prune_empty_parents(self, target: Path) -> None:
        parent = target.parent
        while parent != self.root and parent.is_relative_to(self.root):
            try:
                parent.rmdir()
            except OSError:
                return
            parent = parent.parent

    # -------------------------------------------------------------- rollback
    def _rollback(self, journal: list[_JournalEntry], created_dirs: list[Path]) -> list[str]:
        errors: list[str] = []
        for entry in reversed(journal):
            target = self.root.joinpath(*entry.path.split("/"))
            try:
                if os.path.lexists(target) and not (target.is_dir() and not target.is_symlink()):
                    os.unlink(target)
                if entry.kind == "file":
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(entry.backup, target)  # type: ignore[arg-type]
                elif entry.kind == "symlink":
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(entry.link_target, target)  # type: ignore[arg-type]
            except OSError as exc:
                errors.append(f"{entry.path}: {exc}")
        for directory in reversed(created_dirs):
            try:
                directory.rmdir()
            except OSError:
                pass
        return errors

    def _prune_old_backups(self) -> None:
        backups_dir = self.work_dir / "backups"
        entries = sorted(p for p in backups_dir.iterdir() if p.is_dir())
        for old in entries[:-KEEP_BACKUPS]:
            shutil.rmtree(old, ignore_errors=True)
