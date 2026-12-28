from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.api.auth import current_subject
from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.schemas.research import (
    AuditEventPage, ResearchCancelAccepted, ResearchSessionCreate, ResearchSessionCreated,
    ResearchSessionStatus, ResearchStartAccepted, ResearchStartRequest,
)
from app.services import sessions
from app.services.idempotency import mutate

router = APIRouter(prefix="/sessions", tags=["sessions"])
Database = Annotated[Session, Depends(get_db)]
Subject = Annotated[str, Depends(current_subject)]
Config = Annotated[Settings, Depends(get_settings)]
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]+$")]


@router.post("", status_code=201, response_model=ResearchSessionCreated)
def create_session(
    body: ResearchSessionCreate, subject: Subject, key: Key, db: Database, settings: Config,
) -> JSONResponse:
    return mutate(
        db, subject, "sessions", key, body, 201,
        lambda: sessions.create(db, subject, body, settings),
    )


@router.post("/{id}/start", status_code=202, response_model=ResearchStartAccepted)
def start_session(
    id: UUID, body: ResearchStartRequest, subject: Subject, key: Key, db: Database, settings: Config,
) -> JSONResponse:
    return mutate(
        db, subject, f"sessions/{id}/start", key, body, 202,
        lambda: sessions.start(db, subject, id, body.expected_revision, settings),
    )


@router.post("/{id}/resume", status_code=202, response_model=ResearchStartAccepted)
def resume_session(
    id: UUID, body: ResearchStartRequest, subject: Subject, key: Key, db: Database, settings: Config,
) -> JSONResponse:
    return mutate(
        db, subject, f"sessions/{id}/resume", key, body, 202,
        lambda: sessions.start(db, subject, id, body.expected_revision, settings, resume=True),
    )


@router.post("/{id}/cancel", status_code=202, response_model=ResearchCancelAccepted)
def cancel_session(
    id: UUID, body: ResearchStartRequest, subject: Subject, key: Key, db: Database,
) -> JSONResponse:
    return mutate(
        db, subject, f"sessions/{id}/cancel", key, body, 202,
        lambda: sessions.cancel(db, subject, id, body.expected_revision),
    )


@router.get("/{id}")
def get_session(id: UUID, subject: Subject, db: Database) -> ResearchSessionStatus:
    return sessions.status(db, subject, id)


@router.get("/{id}/events")
def get_events(
    id: UUID, subject: Subject, db: Database,
    cursor: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> AuditEventPage:
    return sessions.events(db, subject, id, cursor, limit)
