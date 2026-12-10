"""Append-only audit log: who did what, and when. Never any content.

One JSON object per line: time, actor (token name), project (``-`` when the call names none), client address,
HTTP method, path, status and duration. The query string, request/response bodies, prompts, file contents and
tokens are never written. The file is
rotated to ``audit.jsonl.1`` at a size limit so it cannot fill the disk.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger(__name__)

MAX_BYTES = 10 * 1024 * 1024
_SAFE = re.compile(r"[^\x20-\x7e]")


class AuditLog:
    def __init__(self, path: Path, max_bytes: int = MAX_BYTES) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, **fields: Any) -> None:
        entry = {"ts": datetime.now(UTC).isoformat(timespec="milliseconds"), **fields}
        line = json.dumps(entry, ensure_ascii=True, separators=(",", ":")) + "\n"
        try:
            with self._lock:
                self._rotate()
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as stream:
                    stream.write(line)
        except OSError as exc:  # auditing must never take the API down
            log.error("cannot write the audit log: %s", exc)

    def _rotate(self) -> None:
        try:
            if self.path.stat().st_size < self.max_bytes:
                return
        except FileNotFoundError:
            return
        os.replace(self.path, self.path.with_name(self.path.name + ".1"))


class AuditMiddleware:
    """Records every API call (and every rejected one) once the response status is known."""

    def __init__(self, app: ASGIApp, audit: AuditLog) -> None:
        self.app = app
        self.audit = audit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            await self.app(scope, receive, send)
            return
        started = time.monotonic()
        began = datetime.now(UTC).isoformat(timespec="milliseconds")
        state = scope.setdefault("state", {})
        status = 500

        async def capture(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, capture)
        finally:
            client = scope.get("client")
            self.audit.record(
                ts=began,
                actor=_SAFE.sub("?", str(state.get("actor") or "-")),
                project=_SAFE.sub("?", str(state.get("project") or "-")),
                client=client[0] if client else "-",
                method=scope["method"],
                path=_SAFE.sub("?", scope["path"]),
                status=status,
                ms=round((time.monotonic() - started) * 1000),
            )
