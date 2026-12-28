from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from app.services.state import JobStatus, State


class ResearchSessionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    question: str = Field(min_length=10, max_length=2_000)
    scope: dict[str, JsonValue] = Field(default_factory=dict)

    @field_validator("question", mode="before")
    @classmethod
    def trim_question(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = value.strip()
            if not value:
                raise ValueError("Question must not be blank")
        return value


class ResearchSessionCreated(BaseModel):
    session_id: UUID
    state: State
    state_version: int
    evidence_revision: int
    created_at: datetime


class ResearchStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1, strict=True)


class ResearchJobSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    job_id: UUID = Field(validation_alias="id")
    stage: str
    status: JobStatus
    attempt: int
    input_revision: int
    max_attempts: int
    next_run_at: datetime
    heartbeat_at: datetime | None
    lease_expires_at: datetime | None
    checkpoint: dict[str, Any] = Field(validation_alias="checkpoint_json")
    error_code: str | None = None
    created_at: datetime
    finished_at: datetime | None = None


class ResearchStartAccepted(BaseModel):
    session_id: UUID
    job_id: UUID
    state: State
    state_version: int
    evidence_revision: int
    status_url: str


class ResearchSessionStatus(BaseModel):
    session_id: UUID
    question: str
    scope: dict[str, Any]
    state: State
    state_version: int
    evidence_revision: int
    cancel_requested: bool
    limits: dict[str, Any]
    created_at: datetime
    updated_at: datetime
    last_job: ResearchJobSummary | None = None


class ResearchCancelAccepted(BaseModel):
    session_id: UUID
    state: State
    state_version: int
    cancel_requested: bool


class AuditEventItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    sequence: int
    event_type: str
    actor_subject: str
    object_ref: str | None
    payload: dict[str, Any] = Field(validation_alias="payload_json")
    created_at: datetime


class AuditEventPage(BaseModel):
    items: list[AuditEventItem]
    next_cursor: int | None
