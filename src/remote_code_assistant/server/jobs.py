"""In-memory, asynchronous execution management."""

from __future__ import annotations

import codecs
import hashlib
import io
import logging
import os
import re
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import uuid4

from remote_code_assistant.config import AgentConfig
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.domain.models import ChangeSet, ChangeSetRequest, FileChangeSummary, SkippedFile
from remote_code_assistant.models import AgentRequest, JobLogs, JobResponse
from remote_code_assistant.server.agents import AgentRegistry, CodingAgent, missing_token_message
from remote_code_assistant.server.notify import Notifier
from remote_code_assistant.server.store import JobStore, StoredJob
from remote_code_assistant.sync.snapshot_service import SnapshotService

log = logging.getLogger(__name__)
TERMINAL = {"completed", "failed", "cancelled", "timeout"}
# The changes of this many most recent jobs stay available for /pull --job; each can hold a full snapshot.
KEPT_JOB_CHANGES = 5


def _identity(change: FileChangeSummary) -> tuple[str, str, str | None, str | None]:
    return change.path, change.operation.value, change.old_path, change.sha256


@dataclass
class _Job:
    # ``None`` for a job restored from the store: the prompt is deliberately never persisted.
    request: AgentRequest | None
    response: JobResponse
    idempotency_key: str = ""
    request_digest: str = ""
    restored: bool = False
    logs: io.StringIO = field(default_factory=io.StringIO)
    log_loaded: bool = True
    output_bytes: int = 0
    truncated: bool = False
    stop: threading.Event = field(default_factory=threading.Event)
    stop_reason: str | None = None
    # What already differed from HEAD when the job started; None when that could not be recorded.
    baseline: set[tuple[str, str, str | None, str | None]] | None = None
    changes: ChangeSet | None = None
    agent: CodingAgent | None = None
    settings: AgentConfig | None = None
    token: str | None = None


def request_digest(request: AgentRequest) -> str:
    # Keep 3.4 Copilot digests replayable after upgrading; other providers must remain distinct.
    excluded = {"agent"} if request.agent == "copilot" else None
    return hashlib.sha256(request.model_dump_json(exclude=excluded).encode("utf-8")).hexdigest()


class JobSlots:
    """How many jobs may run at once across every project of a server (``execution.max_concurrent_jobs``).

    One instance is shared by the job managers of all projects. Taking a slot never blocks: a full server
    refuses the new job instead of queueing it behind an unknown amount of work.
    """

    def __init__(self, limit: int = 1) -> None:
        if limit < 1:
            raise ValueError("at least one job must be allowed to run")
        self.limit = limit
        self._active = 0
        self._lock = threading.Lock()

    @property
    def active(self) -> int:
        with self._lock:
            return self._active

    def try_acquire(self) -> bool:
        with self._lock:
            if self._active >= self.limit:
                return False
            self._active += 1
            return True

    def release(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)


class JobManager:
    def __init__(
        self, service: SnapshotService, agent: CodingAgent, settings: AgentConfig, token: str | None,
        *, store: JobStore | None = None, notifier: Notifier | None = None,
        name: str | None = None, slots: JobSlots | None = None,
        registry: AgentRegistry | None = None,
        agent_settings: dict[str, AgentConfig] | None = None,
        agent_tokens: dict[str, str | None] | None = None,
        redact_secrets: tuple[str, ...] = (),
    ) -> None:
        self.service = service
        self.name = name or service.root.name  # the project's public name (not necessarily its folder name)
        self.slots = slots
        self.agent = agent
        self.settings = settings
        self.token = token
        self.registry = registry or AgentRegistry()
        if registry is None:
            self.registry.register(agent, name=agent.name or "copilot")
        default_name = agent.name or "copilot"
        self.agent_settings = agent_settings if agent_settings is not None else {default_name: settings}
        self.agent_tokens = agent_tokens if agent_tokens is not None else {default_name: token}
        secrets = sorted(
            {value for value in (token, *self.agent_tokens.values(), *redact_secrets) if value},
            key=len, reverse=True,
        )
        pattern = "|".join(re.escape(secret) for secret in secrets)
        self._secret_pattern = re.compile(pattern) if pattern else None
        self._stream_secret_pattern = re.compile(pattern.encode("utf-8")) if pattern else None
        self._redaction_tail = max((len(secret.encode("utf-8")) - 1 for secret in secrets), default=0)
        self.store = store
        self.notifier = notifier
        self.lock = threading.RLock()
        self.jobs: dict[str, _Job] = {}
        self.keys: dict[str, str] = {}
        self.threads: dict[str, threading.Thread] = {}
        self.paused_reason: str | None = None
        self._retained: deque[str] = deque()
        if store is not None:
            self._restore(store)

    def _restore(self, store: JobStore) -> None:
        for stored in store.load():
            job = _Job(
                None, stored.response, stored.idempotency_key, stored.request_digest,
                restored=True, log_loaded=False,
            )
            self.jobs[stored.response.id] = job
            self.keys[stored.idempotency_key] = stored.response.id
        if self.jobs:
            log.info("restored %d job(s) from %s", len(self.jobs), store.directory)

    @property
    def persistent(self) -> bool:
        return self.store is not None

    def redact(self, text: str) -> str:
        return self._secret_pattern.sub("[REDACTED]", text) if self._secret_pattern is not None else text

    def _persist(self, job: _Job) -> None:
        """Write the job's record (lock held)."""
        if self.store is not None:
            self.store.save(StoredJob(job.response.model_copy(deep=True), job.idempotency_key, job.request_digest))

    @contextmanager
    def paused(self, reason: str) -> Iterator[None]:
        """Reject new jobs while a repository operation runs; fail if a job is active."""
        with self.lock:
            if any(job.response.status not in TERMINAL for job in self.jobs.values()):
                raise RuntimeError("an agent job is running; wait for it to finish or cancel it first")
            if self.paused_reason:
                raise RuntimeError(self.paused_reason)
            self.paused_reason = reason
        try:
            yield
        finally:
            with self.lock:
                self.paused_reason = None

    def create(self, request: AgentRequest) -> JobResponse:
        settings = self.agent_settings.get(request.agent)
        agent = self.registry.get(request.agent)
        if settings is None or agent is None:
            raise ConfigurationError(f"no adapter is registered for agent: {request.agent}")
        token = self.agent_tokens.get(request.agent)
        if not settings.enabled:
            raise ConfigurationError(f"{request.agent} execution is disabled on the server")
        if request.project != self.name:
            raise LookupError("unknown project")
        if not request.prompt.strip():
            raise ConfigurationError("prompt cannot be empty")
        if request.timeout is not None and request.timeout > settings.max_timeout:
            raise ConfigurationError("requested timeout exceeds the server limit")
        if not request.dry_run and agent.requires_token and not token:
            raise ConfigurationError(missing_token_message(request.agent, verb="configured"))
        if token and ("\n" in token or "\r" in token):
            raise ConfigurationError(f"{request.agent} token contains a newline")
        with self.lock:
            digest = request_digest(request)
            existing = self.keys.get(request.idempotency_key)
            if existing:
                job = self.jobs[existing]
                if job.request_digest != digest:
                    raise ValueError("idempotency key was already used for a different request")
                return job.response.model_copy(deep=True)
            if self.paused_reason:
                raise RuntimeError(self.paused_reason)
            if any(job.response.status not in TERMINAL for job in self.jobs.values()):
                raise RuntimeError("another job is already running for this project")
            if len(self.jobs) >= settings.max_jobs:
                if self.store is None:
                    raise RuntimeError("job history is full; restart the server to clear it")
                self._forget_oldest()
            if self.slots is not None and not self.slots.try_acquire():
                raise RuntimeError(
                    f"the server is already running {self.slots.limit} job(s) "
                    "(execution.max_concurrent_jobs); wait for one to finish or cancel it"
                )
            job_id = uuid4().hex
            job = _Job(request, JobResponse(
                id=job_id, project=request.project, agent=request.agent, status="pending", created_at=datetime.now(UTC),
            ), request.idempotency_key, digest, agent=agent, settings=settings, token=token)
            self.jobs[job_id] = job
            self.keys[request.idempotency_key] = job_id
            try:
                self._persist(job)
                thread = threading.Thread(target=self._run, args=(job,), daemon=True, name=f"rca-{job_id}")
                self.threads[job_id] = thread
                thread.start()
            except BaseException:
                # The job never started, so it must not keep a slot (or a history entry) either.
                if self.slots is not None:
                    self.slots.release()
                self.jobs.pop(job_id, None)
                self.keys.pop(request.idempotency_key, None)
                self.threads.pop(job_id, None)
                raise
            return job.response.model_copy(deep=True)

    def _forget_oldest(self) -> None:
        """Make room by dropping the oldest finished job from memory (its files go at the next start)."""
        oldest = next(iter(self.jobs))
        job = self.jobs.pop(oldest)
        self.keys.pop(job.idempotency_key, None)
        self.threads.pop(oldest, None)
        if oldest in self._retained:
            self._retained.remove(oldest)

    def shutdown(self) -> None:
        with self.lock:
            for job in self.jobs.values():
                if job.response.status not in TERMINAL:
                    job.stop_reason = "cancelled"
                    job.stop.set()
            threads = list(self.threads.values())
        for thread in threads:
            thread.join(timeout=30)
            if thread.is_alive():
                log.error("job %s did not stop during server shutdown", thread.name)
        if self.store is not None:
            self.store.close()

    def get(self, job_id: str) -> JobResponse:
        with self.lock:
            return self._get(job_id).response.model_copy(deep=True)

    def list(self) -> list[JobResponse]:
        with self.lock:
            return [job.response.model_copy(deep=True) for job in self.jobs.values()]

    def logs(self, job_id: str, offset: int) -> JobLogs:
        with self.lock:
            job = self._get(job_id)
            output = self._output(job)
            if offset > len(output):
                raise ValueError("log offset exceeds available output")
            return JobLogs(
                lines=[output[offset:]] if offset < len(output) else [],
                next_offset=len(output), status=job.response.status,
            )

    def _output(self, job: _Job) -> str:
        """The job's output so far; a restored job's is read back from disk the first time it is asked for."""
        if not job.log_loaded and self.store is not None:
            job.logs.write(self.store.read_log(job.response.id))
            job.log_loaded = True
        return job.logs.getvalue()

    def changes(self, job_id: str) -> ChangeSet:
        """The files this job changed, with contents. Raises ``LookupError`` (unknown/forgotten job) or
        ``RuntimeError`` (no snapshot to give: still running, or it never produced one)."""
        with self.lock:
            job = self._get(job_id)
            if job.response.status not in TERMINAL:
                raise RuntimeError("the job has not finished yet; wait for it or follow it with /logs --follow")
            if job.changes is not None:
                return job.changes
            if job.response.change_id is None:
                raise RuntimeError("the job produced no snapshot (it was a dry run, or it stopped before the agent ran)")
            if job.restored:
                raise LookupError(
                    "the changes of this job were not kept across a server restart; "
                    "use /pull to take the current remote changes"
                )
            if job.baseline is None:
                raise RuntimeError(
                    "the server could not capture the repository before this job, so its changes cannot be isolated; "
                    "use /pull to review all current remote changes"
                )
            raise LookupError(
                f"the changes of this job are no longer kept (the server keeps the last {KEPT_JOB_CHANGES} jobs'); "
                "use /pull to take the current remote changes"
            )

    def cancel(self, job_id: str) -> JobResponse:
        with self.lock:
            job = self._get(job_id)
            if job.response.status not in TERMINAL:
                job.stop_reason = "cancelled"
                job.stop.set()
            return job.response.model_copy(deep=True)

    def _get(self, job_id: str) -> _Job:
        try:
            return self.jobs[job_id]
        except KeyError as exc:
            raise LookupError("job not found") from exc

    def _append(self, job: _Job, text: str, *, notice: bool = False) -> None:
        if not text:
            return
        with self.lock:
            if notice:
                job.logs.write(text)
                self._persist_output(job, text)
                return
            if job.truncated:
                return
            remaining = (job.settings or self.settings).max_output_bytes - job.output_bytes
            data = text.encode("utf-8")
            kept = data[:remaining].decode("utf-8", "ignore")
            job.logs.write(kept)
            job.output_bytes += min(len(data), remaining)
            if len(data) > remaining:
                kept += "\n[output truncated by server]\n"
                job.logs.write("\n[output truncated by server]\n")
                job.truncated = True
            self._persist_output(job, kept)

    def _persist_output(self, job: _Job, text: str) -> None:
        if self.store is not None and text:
            self.store.append_log(job.response.id, text)

    def _run(self, job: _Job) -> None:
        request = job.request
        assert request is not None
        agent = job.agent or self.agent
        try:
            with self.lock:
                if job.stop.is_set():
                    job.response.status = "cancelled"
                    return
                job.response.status = "running"
                self._persist(job)
            version, arguments = agent.prepare_arguments(
                request.prompt, request.model, allow_all=request.allow_all, fusion_tier=request.fusion_tier,
            )
            version = self.redact(version)
            with self.lock:
                job.response.version = version
            self._append(job, f"Agent version: {version}\n")
            if job.stop.is_set():
                with self.lock:
                    job.response.status = "cancelled"
                return
            if request.dry_run:
                self._append(job, "Dry run: Agent was not started.\n")
                with self.lock:
                    job.response.status = "completed"
                return
            job.baseline = self._baseline()
            try:
                process = agent.execute(job.response.id, arguments, job.token or "", job.stop)
            except InterruptedError:
                if not job.stop.is_set():
                    raise
                with self.lock:
                    job.response.status = job.stop_reason or "cancelled"
                return
            finished = threading.Event()
            killer = threading.Thread(target=self._monitor, args=(job, finished), daemon=True)
            killer.start()
            try:
                assert process.stdout is not None
                self._read_output(job, process.stdout.fileno())
                exit_code = process.wait()
            finally:
                if process.poll() is None:
                    job.stop.set()
                    process.wait()
                finished.set()
                killer.join()
                if process.stdout is not None:
                    process.stdout.close()
                for warning in agent.finish(job.response.id):
                    self._append(job, self.redact(warning) + "\n", notice=True)
            with self.lock:
                job.response.exit_code = exit_code
            snapshot = self.service.create_change_set(ChangeSetRequest())
            own = self._own_changes(job, snapshot)
            with self.lock:
                job.response.change_id = snapshot.change_id
                job.response.changes = own.to_summary() if own is not None else None
                if own is not None:
                    self._retain(job, own)
                job.response.status = job.stop_reason or ("completed" if exit_code == 0 else "failed")
                if exit_code != 0 and not job.stop_reason:
                    job.response.error = f"{job.response.agent} exited with code {exit_code}"
        except Exception as exc:
            message = self.redact(str(exc))
            log.error("%s job %s failed: %s", job.response.agent, job.response.id, message)
            with self.lock:
                job.response.status = "failed"
                job.response.error = message
        finally:
            try:
                with self.lock:
                    job.response.finished_at = datetime.now(UTC)
                    self._persist(job)
                    finished = job.response.model_copy(deep=True)
                if self.store is not None:
                    self.store.close_log(job.response.id)
            finally:
                if self.slots is not None:
                    self.slots.release()  # only now, with the outcome recorded, may another project start
            if self.notifier is not None:
                self.notifier.job_finished(finished)

    def _baseline(self) -> set[tuple[str, str, str | None, str | None]] | None:
        try:
            return {_identity(change) for change in self.service.status().files}
        except Exception as exc:  # without it the job's changes are simply everything that differs afterwards
            log.warning("could not record the working tree before the job: %s", exc)
            return None

    @staticmethod
    def _own_changes(job: _Job, snapshot: ChangeSet) -> ChangeSet | None:
        """Return job-only files; ambiguous edits to pre-existing files are reported, never included."""
        if job.baseline is None:
            return None

        baseline_paths = {
            os.path.normcase(path)
            for change in job.baseline
            for path in (change[0], change[2])
            if path is not None
        }
        files = []
        skipped = list(snapshot.skipped)
        for change in snapshot.files:
            if _identity(change) in job.baseline:
                continue
            if baseline_paths.intersection(
                os.path.normcase(path) for path in (change.path, change.old_path) if path is not None
            ):
                skipped.append(SkippedFile(
                    path=change.path,
                    reason=(
                        "this file already had changes before the job; /pull --job cannot isolate the job's "
                        "content from that earlier work"
                    ),
                ))
                continue
            files.append(change)
        return snapshot.model_copy(update={
            "files": files,
            "skipped": skipped,
            "total_size": sum(change.size or 0 for change in files),
        })

    def _retain(self, job: _Job, changes: ChangeSet) -> None:
        """Keep ``changes`` for ``/pull --job``, forgetting the oldest beyond :data:`KEPT_JOB_CHANGES` (lock held)."""
        job.changes = changes
        self._retained.append(job.response.id)
        while len(self._retained) > KEPT_JOB_CHANGES:
            self.jobs[self._retained.popleft()].changes = None

    def _monitor(self, job: _Job, finished: threading.Event) -> None:
        assert job.request is not None
        settings = job.settings or self.settings
        timeout = min(job.request.timeout or settings.timeout, settings.max_timeout)
        deadline = time.monotonic() + timeout
        while not finished.wait(0.25):
            if time.monotonic() >= deadline:
                with self.lock:
                    if not job.stop.is_set():
                        job.stop_reason = "timeout"
                        job.stop.set()
            if job.stop.is_set():
                try:
                    (job.agent or self.agent).cancel(job.response.id)
                except ConfigurationError as exc:
                    message = self.redact(str(exc))
                    self._append(job, f"Failed to stop execution: {message}\n")
                    log.error("failed to stop job %s: %s", job.response.id, message)
                # Retry until the execution exits, including startup races.
                finished.wait(0.5)

    def _read_output(self, job: _Job, fd: int) -> None:
        pattern = self._stream_secret_pattern
        pending = b""
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        while True:
            chunk = os.read(fd, 4096)
            pending += chunk
            # Keep enough bytes to match a credential that straddles two reads.
            safe_length = max(0, len(pending) - self._redaction_tail) if chunk else len(pending)
            output = bytearray()
            consumed = 0
            if pattern is not None:
                for match in pattern.finditer(pending):
                    if match.start() >= safe_length:
                        break
                    output.extend(pending[consumed:match.start()])
                    output.extend(b"[REDACTED]")
                    consumed = match.end()
            output.extend(pending[consumed:safe_length])
            pending = pending[max(consumed, safe_length):]
            self._append(job, decoder.decode(bytes(output), final=not chunk))
            if not chunk:
                return
