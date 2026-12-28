from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class ResearchSessionCreate(BaseModel):
    question: str = Field(min_length=10, max_length=2_000)
    scope: dict[str, Any] = Field(default_factory=dict)


class ResearchSessionCreated(BaseModel):
    session_id: UUID
    state: str
    state_version: int
    evidence_revision: int
    created_at: datetime


class ResearchStartRequest(BaseModel):
    expected_revision: int = Field(ge=1)


class ResearchJobSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    job_id: UUID
    stage: str
    status: str
    attempt: int
    checkpoint: dict[str, Any]
    error_code: str | None = None
    created_at: datetime
    finished_at: datetime | None = None


class ResearchStartAccepted(BaseModel):
    session_id: UUID
    job_id: UUID
    state: str
    evidence_revision: int
    status_url: str


class ResearchSessionStatus(BaseModel):
    session_id: UUID
    question: str
    state: str
    state_version: int
    evidence_revision: int
    cancel_requested: bool
    limits: dict[str, Any]
    created_at: datetime
    updated_at: datetime
    last_job: ResearchJobSummary | None = None


class ResearchCancelAccepted(BaseModel):
    session_id: UUID
    state: str
    cancel_requested: bool


class AuditEventItem(BaseModel):
    id: int
    event_type: str
    actor_subject: str
    object_ref: str | None
    payload: dict[str, Any]
    created_at: datetime


class AuditEventPage(BaseModel):
    items: list[AuditEventItem]
    next_cursor: int | None
