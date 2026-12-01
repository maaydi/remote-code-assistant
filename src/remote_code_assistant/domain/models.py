"""Shared API / domain models used by both the server and the client."""

from __future__ import annotations

import base64
import binascii
import hashlib
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from remote_code_assistant.domain.enums import SUPPORTED_MODES, ContentEncoding, FileOperation

API_VERSION = "v1"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FileChangeSummary(_Model):
    """Metadata describing a single changed file (no content)."""

    path: str = Field(min_length=1, description="Path relative to the Git root, '/'-separated.")
    operation: FileOperation
    old_path: str | None = Field(default=None, description="Source path for renames and copies.")
    mode: str | None = Field(default=None, description="Git file mode of the new content.")
    size: int | None = Field(default=None, ge=0)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    oid: str | None = Field(default=None, description="Git blob id of the new content.")
    base_oid: str | None = Field(
        default=None,
        description="Git blob id at server HEAD of the file being replaced/deleted "
        "(`path` for modified/deleted, `old_path` for renamed). Used for conflict detection.",
    )

    @model_validator(mode="after")
    def _check_consistency(self) -> FileChangeSummary:
        op = self.operation
        if op.has_source and not self.old_path:
            raise ValueError(f"{op.value} change requires old_path")
        if not op.has_source and self.old_path:
            raise ValueError(f"{op.value} change must not define old_path")
        if op.has_content:
            if self.mode not in SUPPORTED_MODES:
                raise ValueError(f"unsupported file mode {self.mode!r}")
            if self.size is None or self.sha256 is None or self.oid is None:
                raise ValueError(f"{op.value} change requires size, sha256 and oid")
        return self

    @property
    def display(self) -> str:
        if self.old_path:
            return f"{self.old_path} -> {self.path}"
        return self.path


class FileChange(FileChangeSummary):
    """A changed file including its content (base64 encoded)."""

    content: str | None = None
    encoding: ContentEncoding | None = None

    @model_validator(mode="after")
    def _check_content(self) -> FileChange:
        if self.operation.has_content:
            if self.content is None or self.encoding is None:
                raise ValueError(f"{self.operation.value} change requires content")
        elif self.content is not None:
            raise ValueError("deleted change must not carry content")
        return self

    def decoded_content(self) -> bytes:
        """Decode the content and verify its size and SHA-256 checksum."""
        from remote_code_assistant.domain.exceptions import ChecksumMismatchError

        if self.content is None:
            raise ValueError(f"{self.path}: no content for {self.operation.value} change")
        try:
            data = base64.b64decode(self.content, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ChecksumMismatchError(f"{self.path}: invalid base64 content") from exc
        if len(data) != self.size:
            raise ChecksumMismatchError(
                f"{self.path}: size mismatch (expected {self.size}, got {len(data)})"
            )
        if hashlib.sha256(data).hexdigest() != self.sha256:
            raise ChecksumMismatchError(f"{self.path}: SHA-256 checksum mismatch")
        return data

    def summary(self) -> FileChangeSummary:
        return FileChangeSummary(**self.model_dump(exclude={"content", "encoding"}))


class SkippedFile(_Model):
    path: str
    reason: str


class RepositoryInfo(_Model):
    name: str
    branch: str | None = None
    head: str | None = Field(default=None, description="HEAD commit id, None for unborn branches.")


class ChangeSummary(_Model):
    """Response of GET /api/v1/status."""

    repository: RepositoryInfo
    created_at: datetime
    files: list[FileChangeSummary]
    skipped: list[SkippedFile] = Field(default_factory=list)
    total_size: int = 0


StatusGroup = Literal["staged", "unstaged", "untracked", "renamed", "deleted"]


class DetailedStatus(_Model):
    """Status and overlapping Git-state groups for the same stable snapshot."""

    summary: ChangeSummary
    groups: dict[StatusGroup, list[str]]


class ChangeSet(_Model):
    """Response of POST /api/v1/changes: a consistent snapshot including contents."""

    change_id: str
    repository: RepositoryInfo
    created_at: datetime
    files: list[FileChange]
    skipped: list[SkippedFile] = Field(default_factory=list)
    total_size: int = 0

    def to_summary(self) -> ChangeSummary:
        return ChangeSummary(
            repository=self.repository,
            created_at=self.created_at,
            files=[f.summary() for f in self.files],
            skipped=self.skipped,
            total_size=self.total_size,
        )


class FileDiff(_Model):
    """Unified diff of one changed file, from its state at the server's HEAD to the snapshot."""

    path: str
    operation: FileOperation
    old_path: str | None = None
    binary: bool = False
    diff: str = ""


class ChangeDiff(_Model):
    """Response of GET /api/v1/changes/{id}/diff."""

    change_id: str
    files: list[FileDiff]
    truncated: bool = Field(default=False, description="True when later files were left out to bound the response.")


class ChangeSetRequest(_Model):
    include_untracked: bool = True


class HealthResponse(_Model):
    status: Literal["ok"] = "ok"
    service: str = "remote-code-assistant-server"
    version: str
    api_version: str = API_VERSION


class ErrorResponse(_Model):
    detail: str
