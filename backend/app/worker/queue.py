"""Short transactions only. A lease is a capability, never part of an API response."""

import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import ExecutionLimits, Settings
from app.models import ResearchJob, ResearchSession
from app.services.jobs import audit, database_time, end_attempt
from app.services.state import JobStatus, State, transition

INFRASTRUCTURE = "INFRASTRUCTURE_TEST"


@dataclass(frozen=True)
class Lease:
    session_id: UUID
    job_id: UUID
    token: UUID
    stage: str
    checkpoint: dict[str, Any]


class LeaseLost(Exception):
    """The attempt was cancelled, expired, replaced or already finished."""


def retry_delay(attempt: int) -> timedelta:
    ceiling = min(60, 2 ** min(attempt, 6))
    return timedelta(seconds=random.uniform(ceiling / 2, ceiling))


def remaining(session: ResearchSession) -> float:
    limits = ExecutionLimits.model_validate(session.limits_json)
    return limits.active_deadline_seconds - session.active_seconds


def deadline(session: ResearchSession, job: ResearchJob) -> datetime:
    started = job.attempt_started_at or job.heartbeat_at or job.created_at
    return started + timedelta(seconds=remaining(session))


def resolve(
    db: Session, session: ResearchSession, job: ResearchJob, now: datetime,
    error: str | None, transient: bool,
) -> None:
    # A delayed recovery poll must not charge idle time after the lease expired.
    if min(now, job.lease_expires_at or now) >= deadline(session, job):
        error, transient = "DEADLINE_EXCEEDED", False
    if error is None:
        if job.stage != INFRASTRUCTURE:
            raise ValueError("No research stage has a success handler")
        status = JobStatus.SUCCEEDED
    elif transient and job.attempt < job.max_attempts:
        status = JobStatus.RETRY_WAIT
        job.next_run_at = now + retry_delay(job.attempt)
    else:
        status = JobStatus.FAILED
        if job.stage != INFRASTRUCTURE:
            transition(session, State.FAILED, job.input_revision)
    end_attempt(db, session, job, now, status, error)
    audit(db, session, "worker", f"JOB_{status}", job, error_code=error)


class Queue:
    def __init__(self, factory: sessionmaker[Session], settings: Settings):
        self.factory = factory
        self.lease_duration = timedelta(seconds=settings.worker_lease_seconds)
        self.development = settings.app_env == "development"

    def claim(self) -> Lease | None:
        """Recover one abandoned attempt or claim one runnable job without waiting."""
        ready = and_(
            ResearchJob.status.in_((JobStatus.PENDING, JobStatus.RETRY_WAIT)),
            ResearchJob.next_run_at <= func.now(),
            ResearchJob.attempt < ResearchJob.max_attempts,
        )
        expired = and_(
            ResearchJob.status == JobStatus.RUNNING,
            ResearchJob.lease_expires_at <= func.now(),
        )
        stage_matches = and_(
            ResearchJob.stage == ResearchSession.state,
            ResearchJob.stage.in_((
                State.PLANNING, State.RETRIEVING, State.VERIFYING, State.GENERATING, State.AUDITING,
            )),
        )
        if self.development:
            stage_matches = or_(stage_matches, and_(
                ResearchJob.stage == INFRASTRUCTURE, ResearchSession.state == State.CREATED,
            ))
        query = (
            select(ResearchSession, ResearchJob)
            .join(ResearchJob, ResearchJob.session_id == ResearchSession.id)
            .where(
                or_(ready, expired), stage_matches,
                ResearchSession.state.not_in((State.CANCELLED, State.COMPLETED)),
                ResearchSession.cancel_requested.is_(False),
                ResearchSession.state_version == ResearchJob.input_revision,
            )
            .order_by(ResearchJob.next_run_at, ResearchJob.id)
            .limit(1).with_for_update(skip_locked=True)
        )
        with self.factory.begin() as db:
            row = db.execute(query).first()
            if row is None:
                return None
            session, job = row
            now = database_time(db)
            if job.status == JobStatus.RUNNING:
                resolve(db, session, job, now, "LEASE_EXPIRED", True)
                return None
            job.attempt += 1
            job.status = JobStatus.RUNNING
            job.error_code = None
            job.lease_token = uuid4()
            job.attempt_started_at = job.heartbeat_at = now
            job.lease_expires_at = min(now + self.lease_duration, deadline(session, job))
            audit(db, session, "worker", "JOB_CLAIMED", job)
            return Lease(session.id, job.id, job.lease_token, job.stage, job.checkpoint_json)

    def _locked(self, db: Session, lease: Lease) -> tuple[ResearchSession, ResearchJob, datetime]:
        # Match cancellation's lock order and read the clock *after* any lock wait.
        session = db.get(ResearchSession, lease.session_id, with_for_update=True)
        job = db.get(ResearchJob, lease.job_id, with_for_update=True)
        now = database_time(db)
        if (
            session is None or job is None or job.session_id != session.id
            or job.status != JobStatus.RUNNING or job.lease_token != lease.token
            or job.stage != lease.stage or job.input_revision != session.state_version
            or session.cancel_requested or session.state in (State.CANCELLED, State.COMPLETED)
            or job.lease_expires_at is None or job.lease_expires_at <= now
            or (job.stage == INFRASTRUCTURE and not self.development)
        ):
            raise LeaseLost
        return session, job, now

    def heartbeat(self, lease: Lease) -> None:
        with self.factory.begin() as db:
            session, job, now = self._locked(db, lease)
            job.heartbeat_at = now
            job.lease_expires_at = min(now + self.lease_duration, deadline(session, job))

    def checkpoint(self, lease: Lease, data: dict[str, Any]) -> None:
        with self.factory.begin() as db:
            session, job, _ = self._locked(db, lease)
            job.checkpoint_json = data
            audit(db, session, "worker", "JOB_CHECKPOINT", job)

    def finish(self, lease: Lease, error: str | None, *, transient: bool = False) -> None:
        with self.factory.begin() as db:
            session, job, now = self._locked(db, lease)
            resolve(db, session, job, now, error, transient)
