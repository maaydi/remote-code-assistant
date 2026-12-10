"""Commit pulled remote changes in the server's local repository (never pushes)."""

from __future__ import annotations

import threading
from contextlib import nullcontext

from remote_code_assistant.domain.enums import FileOperation
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.git.commit import author_identity, commit_paths
from remote_code_assistant.models import CommitRequest, CommitResponse
from remote_code_assistant.server.jobs import JobManager
from remote_code_assistant.sync.snapshot_service import SnapshotService


class StaleCommitError(RuntimeError):
    """The server working tree no longer matches the changes the client pulled."""


class CommitService:
    def __init__(self, service: SnapshotService, jobs: JobManager | None = None, name: str | None = None) -> None:
        self.service = service
        self.jobs = jobs
        self.name = name or service.root.name  # the project's public name (not necessarily its folder name)
        self.lock = threading.Lock()

    def commit(self, request: CommitRequest) -> CommitResponse:
        root = self.service.root
        if request.project != self.name:
            raise LookupError("unknown project")
        if not request.message.strip():
            raise ConfigurationError("commit message cannot be empty")
        identity = author_identity(request.author)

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
            commit = commit_paths(
                root, paths, request.message, identity, where="the server", no_verify=request.no_verify
            )
            return CommitResponse(commit=commit, branch=gitcmd.current_branch(root), files=len(request.files))
