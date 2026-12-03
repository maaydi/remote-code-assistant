"""Local ``/commit``: commit, in the local clone, exactly the files the last ``/pull`` wrote. Never pushes."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from remote_code_assistant.domain.exceptions import ApplyError
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.git.commit import author_identity, commit_paths
from remote_code_assistant.sync.applier import MANIFEST_FILE
from remote_code_assistant.sync.inspector import parse_porcelain_v1_z
from remote_code_assistant.sync.journal import PullRecord, latest_pull, mark_committed


@dataclass(frozen=True)
class CommitItem:
    path: str
    code: str  # the two-letter ``git status --short`` state, for display


@dataclass
class CommitPlan:
    record: PullRecord
    items: list[CommitItem] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)  # pulled files that need no commit (same as HEAD, or ignored)
    branch: str | None = None
    already_committed: bool = False


@dataclass(frozen=True)
class CommitOutcome:
    commit: str
    branch: str | None
    files: int
    warnings: list[str]


class LocalCommitService:
    def __init__(self, project: Path) -> None:
        self.root = gitcmd.repo_root(project)

    def plan(self) -> CommitPlan | None:
        """What committing the last pull would commit; None when no pull is on record."""
        record = latest_pull(self.root)
        if record is None:
            return None
        plan = CommitPlan(record, branch=gitcmd.current_branch(self.root), already_committed=record.committed)
        if plan.already_committed:
            return plan
        try:
            entries = json.loads((record.directory / MANIFEST_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ApplyError(f"the record of the last pull is unreadable ({exc}); commit with git instead") from exc
        paths = {entry["path"] for entry in entries}
        status = parse_porcelain_v1_z(gitcmd.run_git(self.root, "status", "--porcelain=v1", "-z", "--untracked-files=all"))
        changed: dict[str, str] = {}
        for entry in status:
            for path in (entry.path, entry.orig_path):
                if path is not None and path in paths:
                    changed[path] = entry.code
        plan.items = [CommitItem(path, changed[path]) for path in sorted(changed)]
        plan.unchanged = sorted(paths - changed.keys())
        return plan

    def commit(self, plan: CommitPlan, message: str, author: str | None = None) -> CommitOutcome:
        identity = author_identity(author)
        commit = commit_paths(self.root, [item.path for item in plan.items], message, identity, where="this machine")
        warnings: list[str] = []
        try:
            mark_committed(plan.record, commit)
        except OSError as exc:
            warnings.append(f"could not record the commit ({exc}); /commit may offer the same pull again")
        return CommitOutcome(commit, gitcmd.current_branch(self.root), len(plan.items), warnings)
