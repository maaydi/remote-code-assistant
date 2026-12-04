"""Durable job history: an append-only JSONL index plus one output file per job.

``jobs.jsonl`` gets one line each time a job's record changes; the last line for an id wins. Output is
appended to ``logs/<job id>.log`` as it is produced. Neither file holds the prompt (only a digest used to
recognise a repeated idempotency key) or the contents of the agent's file changes.

On start-up :meth:`JobStore.load` compacts the index, applies the retention policy and marks jobs that were
still running when the previous server stopped as failed (they cannot be resumed).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO

from remote_code_assistant.models import JobResponse

log = logging.getLogger(__name__)

INDEX = "jobs.jsonl"
LOG_DIR = "logs"
TERMINAL = {"completed", "failed", "cancelled", "timeout"}
INTERRUPTED = "the server stopped while this job was running; the job did not finish"


@dataclass
class StoredJob:
    response: JobResponse
    idempotency_key: str
    request_digest: str


class JobStore:
    def __init__(self, directory: Path, *, retention_days: int, max_jobs: int) -> None:
        self.directory = directory
        self.retention_days = retention_days
        self.max_jobs = max_jobs
        self._lock = threading.Lock()
        self._logs: dict[str, IO[str]] = {}
        (directory / LOG_DIR).mkdir(parents=True, exist_ok=True)

    @property
    def index(self) -> Path:
        return self.directory / INDEX

    def log_path(self, job_id: str) -> Path:
        return self.directory / LOG_DIR / f"{job_id}.log"

    # ------------------------------------------------------------------ restart
    def load(self) -> list[StoredJob]:
        latest: dict[str, StoredJob] = {}
        try:
            lines = self.index.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            lines = []
        for number, line in enumerate(lines, 1):
            try:
                data = json.loads(line)
                latest[data["response"]["id"]] = StoredJob(
                    response=JobResponse.model_validate(data["response"]),
                    idempotency_key=str(data["idempotency_key"]),
                    request_digest=str(data["request_digest"]),
                )
            except (ValueError, KeyError, TypeError) as exc:  # a torn last line after a crash is expected
                log.warning("ignoring unreadable job record %d in %s: %s", number, INDEX, type(exc).__name__)

        for stored in latest.values():
            if stored.response.status not in TERMINAL:
                stored.response.status = "failed"
                stored.response.error = INTERRUPTED
                stored.response.finished_at = datetime.now(UTC)
                self.append_log(stored.response.id, f"\n[{INTERRUPTED}]\n")
                self.close_log(stored.response.id)
        kept = self._retain(sorted(latest.values(), key=_created))
        self._rewrite(kept)
        self._drop_orphan_logs({stored.response.id for stored in kept})
        return kept

    def _retain(self, jobs: list[StoredJob]) -> list[StoredJob]:
        cutoff = datetime.now(UTC) - timedelta(days=self.retention_days)
        return [job for job in jobs if _created(job) >= cutoff][-self.max_jobs:]

    def _rewrite(self, jobs: list[StoredJob]) -> None:
        temporary = self.index.with_name(INDEX + ".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.writelines(_line(job) for job in jobs)
        os.replace(temporary, self.index)

    def _drop_orphan_logs(self, keep: set[str]) -> None:
        for path in (self.directory / LOG_DIR).glob("*.log"):
            if path.stem not in keep:
                try:
                    path.unlink()
                except OSError as exc:
                    log.warning("cannot remove expired job output %s: %s", path.name, exc)

    # ------------------------------------------------------------------ running
    def save(self, job: StoredJob) -> None:
        self._guard(lambda: self._append_index(job))

    def append_log(self, job_id: str, text: str) -> None:
        self._guard(lambda: self._append_text(job_id, text))

    def close_log(self, job_id: str) -> None:
        with self._lock:
            stream = self._logs.pop(job_id, None)
        if stream is not None:
            stream.close()

    def read_log(self, job_id: str) -> str:
        try:
            with open(self.log_path(job_id), encoding="utf-8", errors="replace", newline="") as stream:
                return stream.read()
        except FileNotFoundError:
            return ""

    def close(self) -> None:
        for job_id in list(self._logs):
            self.close_log(job_id)

    def _append_index(self, job: StoredJob) -> None:
        with self._lock:
            fd = os.open(self.index, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as stream:
                stream.write(_line(job))

    def _append_text(self, job_id: str, text: str) -> None:
        with self._lock:
            stream = self._logs.get(job_id)
            if stream is None:
                fd = os.open(self.log_path(job_id), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                stream = self._logs[job_id] = os.fdopen(fd, "a", encoding="utf-8", newline="")
            stream.write(text)
            stream.flush()

    @staticmethod
    def _guard(action: Callable[[], None]) -> None:
        try:
            action()
        except OSError as exc:  # losing history must not fail a running job
            log.error("cannot persist job state: %s", exc)


def _created(job: StoredJob) -> datetime:
    return job.response.created_at or datetime.min.replace(tzinfo=UTC)


def _line(job: StoredJob) -> str:
    return json.dumps({
        "response": json.loads(job.response.model_dump_json()),
        "idempotency_key": job.idempotency_key,
        "request_digest": job.request_digest,
    }, separators=(",", ":")) + "\n"
