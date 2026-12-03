"""Pull use cases: fetch, validate, detect conflicts and apply a snapshot to the local tree."""

from __future__ import annotations

import os
import stat
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.domain.enums import MODE_REGULAR, MODE_SYMLINK, ConflictStrategy, FileOperation
from remote_code_assistant.domain.exceptions import ConflictError, PathValidationError, ServerNotFoundError
from remote_code_assistant.domain.models import ChangeSet, FileChange
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.security.path_validator import safe_join, validate_symlink_target
from remote_code_assistant.sync.applier import FileApplier, backup_base
from remote_code_assistant.sync.conflicts import Action, Conflict, ConflictDetector, Evaluation
from remote_code_assistant.sync.diff import git_patch, patch_name_is_safe, unified_diff, within


@dataclass
class SyncPlan:
    change_set: ChangeSet
    evaluations: list[Evaluation]
    warnings: list[str] = field(default_factory=list)

    @property
    def conflicts(self) -> list[Conflict]:
        return [c for ev in self.evaluations for c in ev.conflicts]

    @property
    def up_to_date(self) -> list[FileChange]:
        return [ev.change for ev in self.evaluations if ev.up_to_date]


@dataclass
class SyncResult:
    applied: list[FileChange] = field(default_factory=list)
    up_to_date: list[FileChange] = field(default_factory=list)
    skipped_conflicts: list[Conflict] = field(default_factory=list)
    overwritten_conflicts: list[Conflict] = field(default_factory=list)
    backup_dir: Path | None = None
    warnings: list[str] = field(default_factory=list)

    def counts(self) -> Counter[FileOperation]:
        return Counter(c.operation for c in self.applied)


@dataclass(frozen=True)
class FileDelta:
    """How one pending change would alter the local file: a unified diff of local -> remote."""

    change: FileChange
    binary: bool = False
    diff: str = ""
    conflicts: list[Conflict] = field(default_factory=list)
    note: str | None = None  # why there is no diff to show


@dataclass
class PatchResult:
    """A patch of the pending changes and the files it could not carry."""

    text: str = ""
    included: list[FileChange] = field(default_factory=list)
    omitted: list[tuple[str, str]] = field(default_factory=list)  # (path, why)


MAX_LOCAL_DIFF_BYTES = 10 * 1024 * 1024


class PullService:
    def __init__(self, project: Path, client: HttpClient) -> None:
        self.root = gitcmd.repo_root(project)
        self.client = client

    def fetch(self, include_untracked: bool = True, job_id: str | None = None) -> ChangeSet:
        """The remote changes to pull: the working tree's, or (``job_id``) only what that job changed."""
        if job_id is None:
            return self.client.create_change_set(include_untracked)
        try:
            return self.client.job_changes(job_id)
        except ServerNotFoundError as exc:
            if str(exc).endswith(": Not Found"):  # the route itself is missing, not the job
                raise ServerNotFoundError(
                    "the server cannot give a job's changes (it is older than 3.2): upgrade it, or use /pull"
                ) from exc
            raise

    def patch(self, plan: SyncPlan, strategy: ConflictStrategy = ConflictStrategy.ABORT) -> PatchResult:
        """A ``git apply``-able patch that turns the local files into the pending remote ones. Never writes."""
        self._enforce(plan, strategy)
        result = PatchResult()
        parts: list[str] = []
        for ev in sorted(plan.evaluations, key=lambda e: e.change.path):
            change = ev.change
            if ev.up_to_date:
                continue
            if ev.conflicts and strategy is ConflictStrategy.SKIP:
                result.omitted.append((change.display, "conflicts with local changes (skipped)"))
                continue
            names = [name for name in (change.old_path, change.path) if name]
            if not all(patch_name_is_safe(name) for name in names):
                result.omitted.append((change.display, "its name cannot be written in a patch"))
                continue
            renamed = change.operation is FileOperation.RENAMED and change.old_path is not None
            source = change.old_path if renamed and change.old_path else change.path
            old, note = self._read_local(source)
            if note:
                result.omitted.append((change.display, note))
                continue
            new = change.decoded_content() if change.operation.has_content else None
            old_mode = MODE_REGULAR
            if old is not None:
                old_mode = gitcmd.worktree_mode(os.lstat(safe_join(self.root, source)), change.mode)
            # A rename whose old file is gone locally can only be written as an addition.
            text = git_patch(
                source if old is not None else change.path, change.path, old, new,
                old_mode=old_mode, new_mode=change.mode or old_mode,
            )
            if text is None:
                result.omitted.append((change.display, "binary or non-UTF-8 content"))
            elif not text:
                result.omitted.append((change.display, "differs only in a way a patch cannot show"))
            else:
                parts.append(text)
                result.included.append(change)
        result.text = "".join(parts)
        return result

    def preview(self, plan: SyncPlan, selector: str = "") -> list[FileDelta]:
        """Diffs of every change a pull would make (``selector``: one file or directory). Never writes."""
        deltas: list[FileDelta] = []
        for ev in plan.evaluations:
            change = ev.change
            if ev.up_to_date:
                continue
            if selector and not any(within(p, selector) for p in (change.path, change.old_path) if p):
                continue
            local_path = change.old_path if change.operation is FileOperation.RENAMED and change.old_path else change.path
            old, note = self._read_local(local_path)
            if note:
                deltas.append(FileDelta(change, conflicts=ev.conflicts, note=note))
                continue
            new = change.decoded_content() if change.operation.has_content else None
            binary, text = unified_diff(local_path, change.path, old, new, old_label=" (local)", new_label=" (remote)")
            deltas.append(FileDelta(change, binary, text, ev.conflicts))
        return deltas

    def _read_local(self, rel: str) -> tuple[bytes | None, str | None]:
        """``(content, None)``; ``(None, None)`` when absent; ``(None, reason)`` when it cannot be compared."""
        target = safe_join(self.root, rel)
        try:
            st = os.lstat(target)
        except (FileNotFoundError, NotADirectoryError):
            return None, None
        if stat.S_ISLNK(st.st_mode):
            return os.fsencode(os.readlink(target)), None
        if stat.S_ISDIR(st.st_mode):
            return None, "a directory exists locally at this path"
        if not stat.S_ISREG(st.st_mode):
            return None, "not a regular file locally"
        if st.st_size > MAX_LOCAL_DIFF_BYTES:
            return None, "local file is too large to compare"
        return target.read_bytes(), None

    def prepare(self, change_set: ChangeSet) -> SyncPlan:
        """Validate every path and checksum, then evaluate conflicts. Never writes."""
        prepared: list[tuple[FileChange, bytes | None]] = []
        seen: dict[str, str] = {}
        for change in change_set.files:
            for path in filter(None, (change.path, change.old_path)):
                safe_join(self.root, path)
            # A path may appear once as a destination; detect server inconsistencies
            # (also case-insensitively, which matters on Windows/macOS).
            key = os.path.normcase(change.path)
            if key in seen:
                raise PathValidationError(f"path {change.path!r} appears more than once in the snapshot")
            seen[key] = change.path
            data = change.decoded_content() if change.operation.has_content else None
            if data is not None and change.mode == MODE_SYMLINK:
                validate_symlink_target(self.root, change.path, data.decode("utf-8", "replace"))
            prepared.append((change, data))

        warnings: list[str] = []
        local_head = gitcmd.head_commit(self.root)
        remote_head = change_set.repository.head
        if remote_head and local_head != remote_head:
            warnings.append(
                f"local HEAD ({(local_head or 'none')[:12]}) differs from server HEAD "
                f"({remote_head[:12]}); conflicts are detected per file content"
            )
        if change_set.repository.name != self.root.name:
            warnings.append(
                f"repository names differ (server: {change_set.repository.name!r}, "
                f"local: {self.root.name!r})"
            )
        evaluations = ConflictDetector(self.root).evaluate(prepared)
        return SyncPlan(change_set, evaluations, warnings)

    @staticmethod
    def _enforce(plan: SyncPlan, strategy: ConflictStrategy) -> None:
        """Refuse the conflicts ``strategy`` does not allow past (all of them, or the ones --force cannot overwrite)."""
        conflicts = plan.conflicts
        unforceable = [c for c in conflicts if not c.forceable]
        if conflicts and (strategy is ConflictStrategy.ABORT
                          or (strategy is ConflictStrategy.FORCE and unforceable)):
            raise ConflictError(unforceable if strategy is ConflictStrategy.FORCE else conflicts)

    def apply(self, plan: SyncPlan, strategy: ConflictStrategy = ConflictStrategy.ABORT) -> SyncResult:
        result = SyncResult()
        self._enforce(plan, strategy)

        actions: list[Action] = []
        for ev in plan.evaluations:
            if ev.up_to_date:
                result.up_to_date.append(ev.change)
                continue
            if ev.conflicts and strategy is ConflictStrategy.SKIP:
                result.skipped_conflicts.extend(ev.conflicts)
                continue
            if ev.conflicts:  # FORCE
                result.overwritten_conflicts.extend(ev.conflicts)
                actions.extend(ev.forced_actions)
            else:
                actions.extend(ev.actions)
            result.applied.append(ev.change)

        if actions:
            applier = FileApplier(self.root, backup_base(self.root))
            outcome = applier.apply(actions, plan.change_set.change_id)
            result.backup_dir = outcome.backup_dir
            result.warnings.extend(outcome.warnings)
        return result
