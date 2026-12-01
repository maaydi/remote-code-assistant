"""Server-Sent Events framing for a job's output (``GET /api/v1/jobs/{id}/stream``).

The stream carries the same log the polling endpoint serves, as events:

* ``log``: ``{"text": ..., "next_offset": N}``, with ``id: N`` so a client resumes from ``Last-Event-ID``;
* ``end``: ``{"status": ..., "next_offset": N}`` once the job reached a final state;
* a comment line (``: keepalive``) while nothing happens, so proxies and clients do not time out.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator

from remote_code_assistant.models import JobLogs
from remote_code_assistant.server.jobs import TERMINAL

POLL_SECONDS = 0.25
HEARTBEAT_SECONDS = 10.0
KEEPALIVE = ": keepalive\n\n"


def event(name: str, offset: int, data: dict[str, object]) -> str:
    return f"id: {offset}\nevent: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def job_events(
    read: Callable[[int], JobLogs], offset: int, *,
    poll: float = POLL_SECONDS, heartbeat: float = HEARTBEAT_SECONDS,
    clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
) -> Iterator[str]:
    """Yield SSE frames from ``offset`` until the job ends. ``read(offset)`` is the polling accessor."""
    last_sent = clock()
    while True:
        batch = read(offset)
        text = "".join(batch.lines)
        if text:
            offset = batch.next_offset
            yield event("log", offset, {"text": text, "next_offset": offset})
            last_sent = clock()
        if batch.status in TERMINAL:
            yield event("end", offset, {"status": batch.status, "next_offset": offset})
            return
        sleep(poll)
        if clock() - last_sent >= heartbeat:
            yield KEEPALIVE
            last_sent = clock()
