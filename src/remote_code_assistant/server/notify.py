"""Tell someone a job has finished: a generic JSON webhook and/or an ntfy-style topic.

The message names the job, its outcome and how many files changed. It never carries the prompt, the output
or file contents. Delivery is best-effort on a background thread; a failure is logged without the URL,
because ntfy topic URLs act as passwords.
"""

from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.request

from remote_code_assistant.config import NotificationSettings
from remote_code_assistant.models import JobResponse

log = logging.getLogger(__name__)


def _post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> None:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - scheme checked in settings
        response.read(1024)


def _duration(job: JobResponse) -> float | None:
    if job.created_at and job.finished_at:
        return round((job.finished_at - job.created_at).total_seconds(), 1)
    return None


class Notifier:
    def __init__(self, settings: NotificationSettings, project: str) -> None:
        self.settings = settings
        self.project = project

    @property
    def enabled(self) -> bool:
        return bool(self.settings.webhook_url or self.settings.ntfy_url)

    def job_finished(self, job: JobResponse) -> None:
        """Send in the background; never raises."""
        if self.enabled:
            threading.Thread(target=self.deliver, args=(job,), daemon=True, name="rca-notify").start()

    def deliver(self, job: JobResponse) -> None:
        if self.settings.webhook_url:
            payload = {
                "event": "job.finished",
                "project": self.project,
                "job_id": job.id,
                "agent": job.agent,
                "status": job.status,
                "exit_code": job.exit_code,
                "files_changed": len(job.changes.files) if job.changes else None,
                "duration_seconds": _duration(job),
                "error": job.error,
            }
            self._send(
                "webhook", self.settings.webhook_url, json.dumps(payload).encode("utf-8"),
                {"Content-Type": "application/json"},
            )
        if self.settings.ntfy_url:
            ok = job.status == "completed"
            changed = f", {len(job.changes.files)} file(s) changed" if job.changes else ""
            self._send(
                "ntfy", self.settings.ntfy_url,
                f"Job {job.id[:8]} {job.status}{changed}.".encode(),
                {
                    "Title": f"RCA {self.project}: job {job.status}".encode("ascii", "replace").decode("ascii"),
                    "Tags": "white_check_mark" if ok else "warning",
                    "Priority": "default" if ok else "high",
                },
            )

    def _send(self, kind: str, url: str, body: bytes, headers: dict[str, str]) -> None:
        try:
            _post(url, body, headers, self.settings.timeout)
        except (OSError, urllib.error.URLError, ValueError) as exc:
            log.warning("%s notification failed (%s)", kind, type(exc).__name__)
