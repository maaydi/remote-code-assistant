"""Metadata exchanged between the client and the single-project server."""

from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict


@dataclass
class ClientMetadata:
    project: str | None = None


class ProjectsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projects: list[str]
