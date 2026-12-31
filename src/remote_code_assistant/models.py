"""Metadata exchanged between the client and the server."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from remote_code_assistant.domain.enums import FusionTier
from remote_code_assistant.domain.models import ChangeSummary, FileChangeSummary


@dataclass
class ClientMetadata:
    project: str | None = None


class ProjectsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projects: list[str]


class ProjectInfo(BaseModel):
    """One project (``GET /api/v1/projects/{name}``): its name and what can run in it. Never a path."""

    name: str
    # Enabled agent names, from configuration only (no agent CLI is started to answer).
    agents: list[str] = Field(default_factory=list)
    execution_enabled: bool = False


class AgentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project: str
    prompt: str = Field(min_length=1, max_length=12000)
    model: str | None = Field(default=None, min_length=1, max_length=128)
    allow_all: bool = False
    fusion_tier: FusionTier | None = None
    timeout: int | None = Field(default=None, gt=0)
    dry_run: bool = False
    idempotency_key: str = Field(min_length=1, max_length=128)
    agent: str = Field(default="copilot", pattern=r"^[a-z][a-z0-9_-]{0,63}$")

    @model_validator(mode="after")
    def validate_fusion_tier(self) -> "AgentRequest":
        if self.fusion_tier is not None and self.model != "fusion":
            raise ValueError("--fusion-tier requires --model fusion")
        return self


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
    no_verify: bool = False


class CommitResponse(BaseModel):
    commit: str
    branch: str | None = None
    files: int


class AgentCapability(BaseModel):
    """What the server can do with one agent right now. Never contains paths or secrets."""

    name: str
    enabled: bool
    available: bool
    version: str | None = None
    runtime: Literal["docker", "host"] | None = None
    missing_flags: list[str] = Field(default_factory=list)
    reason: str | None = None


class LimitsInfo(BaseModel):
    timeout: int
    max_timeout: int
    max_output_bytes: int
    max_jobs: int
    # Additive in 3.4: jobs the whole server runs at once (each project runs one at a time). Older servers omit it.
    max_concurrent_jobs: int = 1


class CapabilitiesResponse(BaseModel):
    """Response of GET /api/v1/capabilities (additive in 3.0)."""

    version: str
    api_version: str
    project: str
    default_agent: str
    agents: list[AgentCapability]
    limits: LimitsInfo
    tls: bool
    started_at: datetime
    # Additive in 3.3; older servers omit them (their job history is memory-only).
    persistent_jobs: bool = False
    retention_days: int | None = None
    token_name: str | None = None
    scopes: list[str] = Field(default_factory=list)
    # Additive in 3.4: the projects this token is limited to; empty means every project of the server.
    token_projects: list[str] = Field(default_factory=list)
