"""Shared writes. The caller owns the transaction and locks the session before its job."""

from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AuditEvent, ResearchJob, ResearchSession, StageRun
from app.services.state import JobStatus


def database_time(db: Session) -> datetime:
    return db.execute(select(func.clock_timestamp())).scalar_one()


def audit(
    db: Session, session: ResearchSession, actor: str, event_type: str,
    job: ResearchJob | None = None, **details: Any,
) -> None:
    payload = {"state": session.state, "state_version": session.state_version, **details}
    if job:
        payload.update(stage=job.stage, attempt=job.attempt, status=job.status)
    db.add(AuditEvent(
        session_id=session.id, actor_subject=actor, event_type=event_type,
        object_ref=str(job.id) if job else None, payload_json=payload,
        created_at=func.clock_timestamp(),
    ))


def enqueue(
    db: Session, session: ResearchSession, stage: str, max_attempts: int,
    checkpoint: dict[str, Any] | None = None,
) -> ResearchJob:
    job = ResearchJob(
        session_id=session.id, input_revision=session.state_version,
        stage=stage, max_attempts=max_attempts, checkpoint_json=checkpoint or {},
        next_run_at=database_time(db),
    )
    db.add(job)
    db.flush()
    audit(db, session, session.owner_subject, "JOB_QUEUED", job)
    return job


def end_attempt(
    db: Session, session: ResearchSession, job: ResearchJob, now: datetime,
    status: JobStatus, error: str | None,
) -> None:
    """Append exactly one outcome per claimed attempt, including a lost lease."""
    if job.status == JobStatus.RUNNING:
        started = job.attempt_started_at or job.heartbeat_at or job.created_at
        finished = min(now, job.lease_expires_at or now)
        session.active_seconds += max(0.0, (finished - started).total_seconds())
        db.add(StageRun(
            job_id=job.id, stage_key=f"{job.id}:{job.attempt}",
            run_status=JobStatus.FAILED if status == JobStatus.RETRY_WAIT else status,
            input_refs={"revision": job.input_revision, "stage": job.stage, "attempt": job.attempt},
            output_refs={"checkpoint": job.checkpoint_json},
            started_at=started, finished_at=finished, error_code=error,
        ))
    job.status = status
    job.error_code = error
    job.finished_at = None if status == JobStatus.RETRY_WAIT else now
    job.lease_token = None
    job.lease_expires_at = None
    job.attempt_started_at = None
