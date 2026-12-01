"""Builds a consistent, checksummed snapshot of the server's pending changes."""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import stat
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from remote_code_assistant.domain.enums import MODE_GITLINK, ContentEncoding, FileOperation
from remote_code_assistant.domain.exceptions import ChangeSetTooLargeError, ConcurrentModificationError
from remote_code_assistant.domain.models import ChangeSet, FileChange, RepositoryInfo, SkippedFile
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.sync.inspector import GitInspector, RepoState, parse_porcelain_v1_z

log = logging.getLogger(__name__)


class _Skip(Exception):
    """Internal signal: the file cannot be transmitted for the given reason."""


@dataclass
class _Planned:
    operation: FileOperation
    path: str
    old_path: str | None = None


@dataclass
class _Collected:
    """A file read from the working tree."""

    data: bytes
    mode: str
    sha256: str
    oid: str = ""


@dataclass
class _Attempt:
    files: list[FileChange] = field(default_factory=list)
    skipped: list[SkippedFile] = field(default_factory=list)
    contents: dict[str, _Collected] = field(default_factory=dict)
    absent: set[str] = field(default_factory=set)


class SnapshotBuilder:
    """Collects pending changes and guarantees they form a consistent snapshot.

    Algorithm (retried up to ``max_attempts`` times):
      1. Fingerprint the repository (HEAD + porcelain status).
      2. Classify changes against HEAD and read file contents.
      3. Re-fingerprint and re-read every collected file; if anything differs
         the working tree changed concurrently and the attempt is discarded.
    """

    def __init__(
        self,
        root: Path,
        *,
        max_file_bytes: int = 100 * 1024 * 1024,
        max_total_bytes: int = 1024 * 1024 * 1024,
        max_attempts: int = 3,
        retry_delay: float = 0.2,
    ) -> None:
        self.root = root.resolve()
        self.inspector = GitInspector(self.root)
        self.max_file_bytes = max_file_bytes
        self.max_total_bytes = max_total_bytes
        self.max_attempts = max_attempts
        self.retry_delay = retry_delay

    # ------------------------------------------------------------------ public
    def build(self, include_untracked: bool = True) -> ChangeSet:
        return self.build_with_state(include_untracked)[0]

    def build_with_state(self, include_untracked: bool = True) -> tuple[ChangeSet, RepoState]:
        for attempt_no in range(1, self.max_attempts + 1):
            before = self.inspector.state(include_untracked)
            attempt = self._collect(before, include_untracked)
            if self._is_stable(before, attempt, include_untracked):
                return ChangeSet(
                    change_id=str(uuid.uuid4()),
                    repository=RepositoryInfo(
                        name=self.root.name, branch=self.inspector.branch(), head=before.head
                    ),
                    created_at=datetime.now(UTC),
                    files=attempt.files,
                    skipped=attempt.skipped,
                    total_size=sum(f.size or 0 for f in attempt.files),
                ), before
            log.warning("working tree changed during snapshot (attempt %d)", attempt_no)
            time.sleep(self.retry_delay)
        raise ConcurrentModificationError(
            f"working tree kept changing during {self.max_attempts} snapshot attempts; "
            "retry when files are no longer being modified"
        )

    # ----------------------------------------------------------- classification
    def _plan(self, state: RepoState, head: dict[str, gitcmd.TreeEntry], include_untracked: bool,
              skipped: list[SkippedFile]) -> list[_Planned]:
        paths: dict[str, None] = {}  # ordered set
        renames: list[tuple[str, str]] = []
        copies: list[tuple[str, str]] = []
        for entry in parse_porcelain_v1_z(state.status):
            if entry.is_ignored:
                continue
            if entry.is_untracked:
                if not include_untracked:
                    continue
                if entry.path.endswith("/"):
                    skipped.append(SkippedFile(path=entry.path, reason="nested Git repository"))
                    continue
                paths[entry.path] = None
            elif entry.is_rename:
                renames.append((entry.orig_path, entry.path))  # type: ignore[arg-type]
            elif entry.is_copy:
                copies.append((entry.orig_path, entry.path))  # type: ignore[arg-type]
            else:
                paths[entry.path] = None

        planned: list[_Planned] = []
        claimed: set[str] = set()
        for old, new in renames:
            if old in head and new not in head and not self._present(old) and self._present(new):
                planned.append(_Planned(FileOperation.RENAMED, new, old))
                claimed.update((old, new))
            else:
                paths.update({old: None, new: None})
        for src, new in copies:
            if new not in head and self._present(new):
                planned.append(_Planned(FileOperation.COPIED, new, src))
                claimed.add(new)
            else:
                paths[new] = None

        for path in paths:
            if path in claimed:
                continue
            tree = head.get(path)
            is_dir = (self.root / path).is_dir() and not (self.root / path).is_symlink()
            # A directory where HEAD has a regular file means "file deleted, directory added";
            # only gitlinks (or new directories staged as gitlinks) are submodules.
            if (tree and tree.mode == MODE_GITLINK) or (tree is None and is_dir):
                skipped.append(SkippedFile(path=path, reason="submodules are not supported"))
                continue
            present = self._present(path)
            if present and tree:
                planned.append(_Planned(FileOperation.MODIFIED, path))
            elif present:
                planned.append(_Planned(FileOperation.ADDED, path))
            elif tree:
                planned.append(_Planned(FileOperation.DELETED, path))
            # neither at HEAD nor on disk (e.g. added to index then removed): nothing to sync
        return planned

    def _present(self, rel: str) -> bool:
        full = self.root / rel
        return full.is_symlink() or full.is_file()

    # -------------------------------------------------------------- collection
    def _collect(self, state: RepoState, include_untracked: bool) -> _Attempt:
        attempt = _Attempt()
        head = self.inspector.head_tree()
        planned = self._plan(state, head, include_untracked, attempt.skipped)

        kept: list[_Planned] = []
        total = 0
        for item in planned:
            try:
                self._check_path(item.path)
                if item.old_path:
                    self._check_path(item.old_path)
                if item.operation.has_content:
                    collected = self._read(item.path, head.get(item.path))
                    total += len(collected.data)
                    if total > self.max_total_bytes:
                        raise ChangeSetTooLargeError(
                            f"snapshot exceeds the configured limit of {self.max_total_bytes} bytes"
                        )
                    attempt.contents[item.path] = collected
                else:
                    attempt.absent.add(item.path)
                if item.old_path and item.operation is FileOperation.RENAMED:
                    attempt.absent.add(item.old_path)
                kept.append(item)
            except _Skip as exc:
                attempt.skipped.append(SkippedFile(path=item.path, reason=str(exc)))

        self._assign_oids(attempt.contents)

        changes: list[FileChange] = []
        for item in kept:
            base_path = item.old_path if item.operation is FileOperation.RENAMED else item.path
            base = head.get(base_path) if item.operation is not FileOperation.ADDED else None
            if item.operation is FileOperation.COPIED:
                base = None
            collected = attempt.contents.get(item.path)
            if (
                item.operation is FileOperation.MODIFIED
                and collected
                and base
                and base.oid == collected.oid
                and base.mode == collected.mode
            ):
                continue  # identical to HEAD (e.g. staged change reverted in worktree)
            changes.append(self._to_change(item, collected, base.oid if base else None))

        attempt.files = sorted(self._infer_renames(changes), key=lambda c: c.path)
        return attempt

    def _check_path(self, rel: str) -> None:
        try:
            rel.encode("utf-8")
        except UnicodeEncodeError:
            raise _Skip("file name is not valid UTF-8") from None
        # Never read through a symlinked parent directory that leaves the repository.
        real_parent = Path(os.path.realpath((self.root / rel).parent))
        if not real_parent.is_relative_to(self.root):
            raise _Skip("path resolves outside the repository")

    def _read(self, rel: str, tree: gitcmd.TreeEntry | None) -> _Collected:
        full = self.root / rel
        st = os.lstat(full)
        mode = gitcmd.worktree_mode(st, tree.mode if tree else None)
        if stat.S_ISLNK(st.st_mode):
            target = os.readlink(full)
            resolved = Path(os.path.normpath(full.parent / target))
            if os.path.isabs(target) or not resolved.is_relative_to(self.root):
                raise _Skip("symbolic link points outside the repository")
            data = os.fsencode(target).replace(b"\\", b"/")
        elif stat.S_ISREG(st.st_mode):
            if st.st_size > self.max_file_bytes:
                raise _Skip(f"file exceeds max_file_bytes ({st.st_size} > {self.max_file_bytes})")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(full, flags)
            with os.fdopen(fd, "rb") as fh:
                data = fh.read(self.max_file_bytes + 1)
            if len(data) > self.max_file_bytes:
                raise _Skip("file exceeds max_file_bytes")
        else:
            raise _Skip("not a regular file or symbolic link")
        return _Collected(data=data, mode=mode, sha256=hashlib.sha256(data).hexdigest())

    def _assign_oids(self, contents: dict[str, _Collected]) -> None:
        oids = gitcmd.hash_worktree_files(self.root, list(contents))
        for path, collected in contents.items():
            collected.oid = oids[path]

    @staticmethod
    def _to_change(item: _Planned, collected: _Collected | None, base_oid: str | None) -> FileChange:
        if collected is None:
            return FileChange(path=item.path, operation=item.operation, base_oid=base_oid)
        return FileChange(
            path=item.path,
            operation=item.operation,
            old_path=item.old_path,
            mode=collected.mode,
            size=len(collected.data),
            sha256=collected.sha256,
            oid=collected.oid,
            base_oid=base_oid,
            content=base64.b64encode(collected.data).decode("ascii"),
            encoding=ContentEncoding.BASE64,
        )

    @staticmethod
    def _infer_renames(changes: list[FileChange]) -> list[FileChange]:
        """Turn an unstaged move (deleted + untracked with identical blob) into a rename."""
        added = {c.oid: c for c in changes if c.operation is FileOperation.ADDED}
        result: list[FileChange] = []
        consumed: set[str] = set()
        for change in changes:
            if change.operation is FileOperation.DELETED and change.base_oid in added:
                target = added.pop(change.base_oid)  # type: ignore[arg-type]
                consumed.add(target.path)
                result.append(
                    target.model_copy(
                        update={
                            "operation": FileOperation.RENAMED,
                            "old_path": change.path,
                            "base_oid": change.base_oid,
                        }
                    )
                )
            else:
                result.append(change)
        return [c for c in result if not (c.operation is FileOperation.ADDED and c.path in consumed)]

    # ------------------------------------------------------------ verification
    def _is_stable(self, before: RepoState, attempt: _Attempt, include_untracked: bool) -> bool:
        if self.inspector.state(include_untracked) != before:
            return False
        for path in attempt.absent:
            if self._present(path):
                return False
        for path, collected in attempt.contents.items():
            try:
                again = self._read(path, None)
            except (OSError, _Skip):
                return False
            if again.sha256 != collected.sha256:
                return False
        return True
