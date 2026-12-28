from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import ExecutionLimits, Settings
from app.models import AuditEvent, ResearchJob, ResearchSession
from app.schemas.research import (
    AuditEventItem, AuditEventPage, ResearchCancelAccepted, ResearchJobSummary,
    ResearchSessionCreate, ResearchSessionCreated, ResearchSessionStatus, ResearchStartAccepted,
)
from app.services.jobs import audit, database_time, end_attempt, enqueue
from app.services.state import ACTIVE, Conflict, JobStatus, State, transition


def create(
    db: Session, subject: str, body: ResearchSessionCreate, settings: Settings,
) -> ResearchSessionCreated:
    session = ResearchSession(
        owner_subject=subject, question=body.question, scope_json=body.scope,
        limits_json=settings.limits.model_dump(),
    )
    db.add(session)
    db.flush()
    audit(db, session, subject, "SESSION_CREATED")
    return ResearchSessionCreated(
        session_id=session.id, state=session.state, state_version=session.state_version,
        evidence_revision=session.evidence_revision, created_at=session.created_at,
    )


def owned(db: Session, subject: str, session_id: UUID, *, lock: bool = False) -> ResearchSession:
    query = select(ResearchSession).where(
        ResearchSession.id == session_id, ResearchSession.owner_subject == subject,
    )
    session = db.scalar(query.with_for_update() if lock else query)
    if session is None:
        raise HTTPException(404, detail={"code": "SESSION_NOT_FOUND"})
    return session


def start(
    db: Session, subject: str, session_id: UUID, revision: int, settings: Settings,
    *, resume: bool = False,
) -> ResearchStartAccepted:
    session = owned(db, subject, session_id, lock=True)
    if session.state_version != revision:
        raise Conflict("STALE_REVISION")
    checkpoint = None
    if resume:
        limits = ExecutionLimits.model_validate(session.limits_json)
        previous = db.scalar(select(ResearchJob).where(
            ResearchJob.session_id == session.id,
        ).order_by(ResearchJob.input_revision.desc()).limit(1))
        if (
            session.state != State.FAILED or previous is None
            or previous.stage != State.PLANNING or previous.status != JobStatus.FAILED
            or previous.error_code == "DEADLINE_EXCEEDED"
            or session.active_seconds >= limits.active_deadline_seconds
        ):
            raise Conflict("NOT_RESUMABLE")
        checkpoint = previous.checkpoint_json
    elif session.state != State.CREATED:
        raise Conflict("INVALID_TRANSITION")

    transition(session, State.PLANNING, revision)
    audit(db, session, subject, "SESSION_RESUMED" if resume else "SESSION_STARTED")
    job = enqueue(db, session, State.PLANNING, settings.worker_max_attempts, checkpoint)
    return ResearchStartAccepted(
        session_id=session.id, job_id=job.id, state=session.state,
        state_version=session.state_version, evidence_revision=session.evidence_revision,
        status_url=f"{settings.api_v1_prefix}/sessions/{session.id}",
    )


def cancel(db: Session, subject: str, session_id: UUID, revision: int) -> ResearchCancelAccepted:
    session = owned(db, subject, session_id, lock=True)
    transition(session, State.CANCELLED, revision)
    job = db.scalar(select(ResearchJob).where(
        ResearchJob.session_id == session.id, ResearchJob.status.in_(ACTIVE),
    ).with_for_update())
    if job:
        end_attempt(db, session, job, database_time(db), JobStatus.CANCELLED, "CANCELLED")
        audit(db, session, subject, "JOB_CANCELLED", job)
    audit(db, session, subject, "SESSION_CANCELLED")
    return ResearchCancelAccepted(
        session_id=session.id, state=session.state, state_version=session.state_version,
        cancel_requested=session.cancel_requested,
    )


def status(db: Session, subject: str, session_id: UUID) -> ResearchSessionStatus:
    # A single snapshot keeps session and last_job consistent across worker commits.
    row = db.execute(
        select(ResearchSession, ResearchJob)
        .outerjoin(ResearchJob, ResearchJob.session_id == ResearchSession.id)
        .where(ResearchSession.id == session_id, ResearchSession.owner_subject == subject)
        .order_by(ResearchJob.input_revision.desc()).limit(1)
    ).first()
    if row is None:
        raise HTTPException(404, detail={"code": "SESSION_NOT_FOUND"})
    session, job = row
    return ResearchSessionStatus(
        session_id=session.id, question=session.question, scope=session.scope_json,
        state=session.state, state_version=session.state_version,
        evidence_revision=session.evidence_revision, cancel_requested=session.cancel_requested,
        limits=session.limits_json, created_at=session.created_at, updated_at=session.updated_at,
        last_job=ResearchJobSummary.model_validate(job) if job else None,
    )


def events(db: Session, subject: str, session_id: UUID, cursor: int, limit: int) -> AuditEventPage:
    owned(db, subject, session_id)
    rows = db.scalars(
        select(AuditEvent).where(AuditEvent.session_id == session_id, AuditEvent.sequence > cursor)
        .order_by(AuditEvent.sequence).limit(limit + 1)
    ).all()
    return AuditEventPage(
        items=[AuditEventItem.model_validate(row) for row in rows[:limit]],
        next_cursor=rows[limit - 1].sequence if len(rows) > limit else None,
    )
