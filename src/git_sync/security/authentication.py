"""Bearer-token authentication for the producer API."""

import hmac
import logging
import secrets

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

log = logging.getLogger(__name__)

MIN_TOKEN_LENGTH = 16
_bearer = HTTPBearer(auto_error=False)


def generate_token() -> str:
    return secrets.token_urlsafe(32)


def tokens_match(expected: str, provided: str | None) -> bool:
    if not provided:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), provided.encode("utf-8"))


class TokenAuthenticator:
    """FastAPI dependency validating ``Authorization: Bearer <token>``.

    This module deliberately avoids ``from __future__ import annotations``: older FastAPI releases
    cannot resolve string annotations on a callable instance's ``__call__``.
    """

    def __init__(self, token: str) -> None:
        if len(token) < MIN_TOKEN_LENGTH:
            raise ValueError(f"token must be at least {MIN_TOKEN_LENGTH} characters long")
        self._token = token

    def __call__(
        self,
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    ) -> None:
        provided = credentials.credentials if credentials else None
        if not tokens_match(self._token, provided):
            client = request.client.host if request.client else "unknown"
            log.warning("rejected unauthenticated request from %s to %s", client, request.url.path)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid or missing bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )
