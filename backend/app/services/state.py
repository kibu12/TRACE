from enum import StrEnum
from types import MappingProxyType

from app.models import ResearchSession


class State(StrEnum):
    CREATED = "CREATED"
    PLANNING = "PLANNING"
    NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"
    RETRIEVING = "RETRIEVING"
    VERIFYING = "VERIFYING"
    AWAITING_REVIEW = "AWAITING_REVIEW"
    GENERATING = "GENERATING"
    AUDITING = "AUDITING"
    COMPLETED = "COMPLETED"
    NEEDS_REVISION = "NEEDS_REVISION"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class JobStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    RETRY_WAIT = "RETRY_WAIT"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


ACTIVE = (JobStatus.PENDING, JobStatus.RUNNING, JobStatus.RETRY_WAIT)
TRANSITIONS = MappingProxyType({
    State.CREATED: (State.PLANNING,),
    State.PLANNING: (State.NEEDS_CLARIFICATION, State.RETRIEVING),
    State.NEEDS_CLARIFICATION: (State.PLANNING,),
    State.RETRIEVING: (State.VERIFYING,),
    State.VERIFYING: (State.RETRIEVING, State.AWAITING_REVIEW),
    State.AWAITING_REVIEW: (State.NEEDS_REVISION, State.GENERATING),
    State.GENERATING: (State.AUDITING,),
    State.AUDITING: (State.NEEDS_REVISION, State.COMPLETED),
    State.NEEDS_REVISION: (State.PLANNING, State.RETRIEVING, State.GENERATING),
    State.FAILED: (State.PLANNING,),
    State.COMPLETED: (),
    State.CANCELLED: (),
})


class Conflict(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def transition(session: ResearchSession, target: State, expected_revision: int) -> None:
    """Caller holds the session row lock. API actions also restrict source states."""
    if session.state_version != expected_revision:
        raise Conflict("STALE_REVISION")
    current = State(session.state)
    permitted = target in TRANSITIONS[current]
    if target == State.CANCELLED:
        permitted = current not in (State.COMPLETED, State.CANCELLED)
    elif target == State.FAILED:
        permitted = current in (
            State.PLANNING, State.RETRIEVING, State.VERIFYING, State.GENERATING, State.AUDITING,
        )
    if not permitted or (session.cancel_requested and target != State.CANCELLED):
        raise Conflict("INVALID_TRANSITION")
    session.state = target
    session.state_version += 1
    session.cancel_requested = target == State.CANCELLED
