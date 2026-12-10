"""Named, scoped API tokens.

A token file holds only SHA-256 digests (the token itself is shown once, when it is created), so a leaked
file does not leak credentials. The file is re-read whenever it changes: add, revoke or rotate tokens with
``rca token`` while the server keeps running.

Scopes are independent of each other:

* ``read``       status, diffs, snapshots, capabilities, job list/output/changes
* ``run``        start and cancel agent jobs
* ``checkpoint`` commit on the server

A token may also be limited to some of the server's projects (``rca token create NAME --projects a,b``);
without that it can reach every project. The single ``RCA_TOKEN`` keeps working and carries every scope for
every project.

This module deliberately avoids ``from __future__ import annotations``: older FastAPI releases cannot
resolve string annotations on a callable instance's ``__call__``.
"""

import hashlib
import hmac
import json
import logging
import os
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from remote_code_assistant.config.models import check_project_name
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.security.authentication import MIN_TOKEN_LENGTH, generate_token
from remote_code_assistant.security.ratelimit import RateLimiter

log = logging.getLogger(__name__)

READ = "read"
RUN = "run"
CHECKPOINT = "checkpoint"
ALL_SCOPES = (READ, RUN, CHECKPOINT)
LEGACY_NAME = "default"
_RELOAD_CHECK_SECONDS = 1.0
_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Principal:
    name: str
    scopes: frozenset[str]
    # ``None``: every project. Otherwise only these.
    projects: frozenset[str] | None = None


@dataclass(frozen=True)
class TokenRecord:
    name: str
    sha256: str
    scopes: tuple[str, ...]
    created_at: str
    # Empty: every project.
    projects: tuple[str, ...] = ()


def digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def parse_projects(value: str | Iterable[str] | None) -> tuple[str, ...]:
    """Project names from ``a,b`` (or a list); empty means "every project"."""
    if value is None:
        return ()
    items = value.split(",") if isinstance(value, str) else list(value)
    names = tuple(dict.fromkeys(item.strip() for item in items if item.strip()))
    try:
        for name in names:
            check_project_name(name)
    except ValueError as exc:
        raise ConfigurationError(str(exc)) from exc
    return names


def parse_scopes(value: str | Iterable[str]) -> tuple[str, ...]:
    items = value.split(",") if isinstance(value, str) else list(value)
    scopes = tuple(dict.fromkeys(item.strip().lower() for item in items if item.strip()))
    if not scopes:
        raise ConfigurationError(f"give at least one scope: {', '.join(ALL_SCOPES)}")
    unknown = [scope for scope in scopes if scope not in ALL_SCOPES]
    if unknown:
        raise ConfigurationError(f"unknown scope {unknown[0]!r}; choose from {', '.join(ALL_SCOPES)}")
    return scopes


def read_records(path: Path) -> list[TokenRecord]:
    """The tokens in ``path``; a missing file is an empty store, a malformed one is an error."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        records = [
            TokenRecord(
                name=str(item["name"]), sha256=str(item["sha256"]).lower(),
                scopes=parse_scopes(item["scopes"]), created_at=str(item.get("created_at", "")),
                projects=parse_projects(item.get("projects")),
            )
            for item in raw["tokens"]
        ]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError, ConfigurationError) as exc:
        raise ConfigurationError(f"cannot read token file {path}: {exc}") from exc
    names = [record.name for record in records]
    if len(set(names)) != len(names):
        raise ConfigurationError(f"token file {path} lists a name twice")
    return records


def write_records(path: Path, records: list[TokenRecord]) -> None:
    payload = {"tokens": [
        {"name": r.name, "sha256": r.sha256, "scopes": list(r.scopes), "created_at": r.created_at,
         # Only written when the token is limited, so a file without restrictions looks exactly as before 3.4.
         **({"projects": list(r.projects)} if r.projects else {})}
        for r in records
    ]}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2)
        os.replace(temporary, path)  # readers never see a half-written file
    except OSError as exc:
        raise ConfigurationError(f"cannot write token file {path}: {exc}") from exc


def create_token(
    path: Path, name: str, scopes: str | Iterable[str], projects: str | Iterable[str] | None = None,
) -> str:
    """Add a token and return it; this is the only moment it exists in clear text.

    ``projects`` limits the token to those project names (default: every project).
    """
    if not name or not name.replace("-", "").replace("_", "").replace(".", "").isalnum():
        raise ConfigurationError("a token name may contain letters, digits, '-', '_' and '.'")
    records = read_records(path)
    if any(record.name == name for record in records):
        raise ConfigurationError(f"a token named {name!r} already exists; revoke it first or rotate it")
    token = generate_token()
    records.append(TokenRecord(
        name, digest(token), parse_scopes(scopes), datetime.now(UTC).isoformat(timespec="seconds"),
        parse_projects(projects),
    ))
    write_records(path, records)
    return token


def revoke_token(path: Path, name: str) -> None:
    records = read_records(path)
    kept = [record for record in records if record.name != name]
    if len(kept) == len(records):
        raise ConfigurationError(f"no token named {name!r}")
    write_records(path, kept)


def rotate_token(path: Path, name: str) -> str:
    """Replace the secret of ``name`` (same scopes); the old one stops working at once."""
    records = read_records(path)
    old = next((record for record in records if record.name == name), None)
    if old is None:
        raise ConfigurationError(f"no token named {name!r}")
    token = generate_token()
    records = [
        TokenRecord(name, digest(token), old.scopes, datetime.now(UTC).isoformat(timespec="seconds"), old.projects)
        if record.name == name else record
        for record in records
    ]
    write_records(path, records)
    return token


class TokenStore:
    """Resolves a presented bearer token to a :class:`Principal`."""

    def __init__(
        self, legacy_token: str | None = None, path: Path | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if legacy_token is not None and len(legacy_token) < MIN_TOKEN_LENGTH:
            raise ValueError(f"token must be at least {MIN_TOKEN_LENGTH} characters long")
        self._legacy = digest(legacy_token) if legacy_token else None
        self.path = path
        self._clock = clock
        self._lock = threading.Lock()
        self._records: list[TokenRecord] = []
        self._signature: tuple[int, int] | None = None
        self._checked = float("-inf")
        if path is not None:
            self._reload(initial=True)

    def authenticate(self, presented: str | None) -> Principal | None:
        if not presented:
            return None
        wanted = digest(presented)
        found: Principal | None = None
        # Compare against every entry (no early exit) so timing does not reveal which one matched.
        if self._legacy is not None and hmac.compare_digest(self._legacy, wanted):
            found = Principal(LEGACY_NAME, frozenset(ALL_SCOPES))
        for record in self._current():
            if hmac.compare_digest(record.sha256, wanted) and found is None:
                found = Principal(
                    record.name, frozenset(record.scopes), frozenset(record.projects) if record.projects else None,
                )
        return found

    def _current(self) -> list[TokenRecord]:
        if self.path is None:
            return []
        with self._lock:
            now = self._clock()
            if now - self._checked >= _RELOAD_CHECK_SECONDS:
                self._checked = now
                self._reload()
            return self._records

    def _reload(self, *, initial: bool = False) -> None:
        try:
            info = self.path.stat() if self.path else None
        except FileNotFoundError:
            info = None
        except OSError as exc:
            log.error("cannot stat the token file: %s", exc)
            return
        signature = (info.st_mtime_ns, info.st_size) if info else None
        if signature == self._signature and not initial:
            return
        try:
            assert self.path is not None
            self._records = read_records(self.path)
        except ConfigurationError as exc:
            if initial:
                raise
            # Keep serving the last good list rather than locking everybody out (or letting everybody in).
            log.error("%s; keeping the previous tokens", exc)
            return
        self._signature = signature
        if not initial:
            log.info("reloaded %d token(s) from the token file", len(self._records))

    def scopes_of(self, name: str) -> list[str]:
        if name == LEGACY_NAME and self._legacy is not None:
            return list(ALL_SCOPES)
        return next((list(record.scopes) for record in self._current() if record.name == name), [])

    def projects_of(self, name: str) -> list[str]:
        """The projects a token is limited to; empty when it can reach all of them."""
        if name == LEGACY_NAME and self._legacy is not None:
            return []
        return next((list(record.projects) for record in self._current() if record.name == name), [])

    def __len__(self) -> int:
        return len(self._records) + (1 if self._legacy else 0)


class ScopedAuthenticator:
    """FastAPI dependency: valid bearer token (401), required scope (403), request budget (429)."""

    def __init__(
        self, store: TokenStore, scope: str | None, limiter: RateLimiter | None = None,
        failures: RateLimiter | None = None,
    ) -> None:
        self.store = store
        self.scope = scope
        self.limiter = limiter
        self.failures = failures

    def __call__(
        self,
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    ) -> Principal:
        client = request.client.host if request.client else "unknown"
        if self.failures is not None:
            self._throttle(self.failures.check(client, consume=False))
        principal = self.store.authenticate(credentials.credentials if credentials else None)
        if principal is None:
            if self.failures is not None:
                self.failures.check(client)
            log.warning("rejected unauthenticated request from %s to %s", client, request.url.path)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid or missing bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        request.state.actor = principal.name
        request.state.principal = principal  # the project check of the route reads the token's project limits
        if self.limiter is not None:
            self._throttle(self.limiter.check(principal.name))
        if self.scope is not None and self.scope not in principal.scopes:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"this token lacks the '{self.scope}' scope",
            )
        return principal

    @staticmethod
    def _throttle(retry_after: float | None) -> None:
        if retry_after is not None:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="too many requests; slow down",
                headers={"Retry-After": str(max(1, int(retry_after + 0.999)))},
            )
