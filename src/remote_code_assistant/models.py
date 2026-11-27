"""Metadata exchanged between the client and the single-project server."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from remote_code_assistant.domain.models import ChangeSummary, FileChangeSummary


@dataclass
class ClientMetadata:
    project: str | None = None


class ProjectsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projects: list[str]


class AgentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project: str
    prompt: str = Field(min_length=1, max_length=12000)
    model: str | None = Field(default=None, min_length=1, max_length=128)
    timeout: int | None = Field(default=None, gt=0)
    dry_run: bool = False
    idempotency_key: str = Field(min_length=1, max_length=128)


class JobResponse(BaseModel):
    id: str
    project: str
    status: Literal["pending", "running", "completed", "failed", "cancelled", "timeout"]
    version: str | None = None
    exit_code: int | None = None
    change_id: str | None = None
    changes: ChangeSummary | None = None
    error: str | None = None
    # Additive in 3.0; older servers omit them.
    agent: str = "copilot"
    created_at: datetime | None = None
    finished_at: datetime | None = None


class JobLogs(BaseModel):
    lines: list[str]
    next_offset: int
    status: Literal["pending", "running", "completed", "failed", "cancelled", "timeout"]


class JobsResponse(BaseModel):
    jobs: list[JobResponse]


class CommitRequest(BaseModel):
    """Commit exactly the remote changes the client verified it has pulled."""

    model_config = ConfigDict(extra="forbid")

    project: str
    message: str = Field(min_length=1, max_length=10000)
    author: str | None = Field(default=None, min_length=1, max_length=256)
    head: str | None = None
    files: list[FileChangeSummary] = Field(min_length=1)


class CommitResponse(BaseModel):
    commit: str
    branch: str | None = None
    files: int
