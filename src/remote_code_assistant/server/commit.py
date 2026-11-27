"""Commit pulled remote changes in the server's local repository (never pushes)."""

from __future__ import annotations

import os
import re
import threading
from contextlib import nullcontext

from remote_code_assistant.domain.enums import FileOperation
from remote_code_assistant.domain.exceptions import ConfigurationError, GitCommandError
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.models import CommitRequest, CommitResponse
from remote_code_assistant.server.jobs import JobManager
from remote_code_assistant.sync.snapshot_service import SnapshotService

_AUTHOR = re.compile(r"([^<>\r\n]*[^<>\s])\s*<([^<>\s]+)>")


def _nul(paths: list[str]) -> bytes:
    return b"".join(path.encode("utf-8") + b"\0" for path in paths)


class StaleCommitError(RuntimeError):
    """The server working tree no longer matches the changes the client pulled."""


class CommitService:
    def __init__(self, service: SnapshotService, jobs: JobManager | None = None) -> None:
        self.service = service
        self.jobs = jobs
        self.lock = threading.Lock()

    def commit(self, request: CommitRequest) -> CommitResponse:
        root = self.service.root
        if request.project != root.name:
            raise LookupError("unknown project")
        if not request.message.strip():
            raise ConfigurationError("commit message cannot be empty")
        identity: list[str] = []
        if request.author is not None:
            match = _AUTHOR.fullmatch(request.author.strip())
            if not match:
                raise ConfigurationError('author must look like "Name <email>"')
            identity = ["-c", f"user.name={match[1].strip()}", "-c", f"user.email={match[2]}"]

        guard = self.jobs.paused("a commit is in progress") if self.jobs else nullcontext()
        with self.lock, guard:
            current = self.service.status()
            expected = sorted(request.files, key=lambda change: change.path)
            if current.repository.head != request.head or sorted(current.files, key=lambda c: c.path) != expected:
                raise StaleCommitError(
                    "remote changes differ from the pulled changes; run /pull again before /checkpoint"
                )
            paths = sorted({
                path for change in request.files
                for path in (change.path, change.old_path if change.operation is FileOperation.RENAMED else None)
                if path
            })
            present = [path for path in paths if os.path.lexists(root / path)]
            removed = [path for path in paths if path not in present]
            options = ("--pathspec-from-file=-", "--pathspec-file-nul")
            try:
                if removed:
                    gitcmd.run_git(root, "rm", "-q", "--cached", "--ignore-unmatch", *options, input=_nul(removed))
                if present:
                    gitcmd.run_git(root, "add", "--all", *options, input=_nul(present))
                gitcmd.run_git(
                    root, *identity, "commit", "--quiet", "--only", "-m", request.message, *options,
                    input=_nul(paths),
                )
            except GitCommandError as exc:
                if "tell me who you are" in exc.stderr or "empty ident" in exc.stderr:
                    raise ConfigurationError(
                        'Git identity is not configured on the server; use --author "Name <email>"'
                    ) from exc
                raise
            commit = gitcmd.head_commit(root)
            if commit is None:
                raise GitCommandError(["commit"], 1, "commit was not created")
            return CommitResponse(commit=commit, branch=gitcmd.current_branch(root), files=len(request.files))
