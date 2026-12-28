import pytest

from app.core.config import ExecutionLimits
from app.models import ResearchSession
from app.services.state import Conflict, State, transition
from app.worker.queue import retry_delay


def test_conflict_preserves_code_and_exception_message():
    for error in (Conflict("INVALID_TRANSITION"), Conflict(code="INVALID_TRANSITION")):
        assert error.code == "INVALID_TRANSITION"
        assert error.args == ("INVALID_TRANSITION",)
        assert str(error) == "INVALID_TRANSITION"


def test_reviewed_path_and_revision():
    session = ResearchSession(state="CREATED", state_version=1)
    for version, state in enumerate((
        State.PLANNING, State.NEEDS_CLARIFICATION, State.PLANNING, State.RETRIEVING,
        State.VERIFYING, State.AWAITING_REVIEW, State.GENERATING, State.AUDITING,
        State.NEEDS_REVISION, State.GENERATING, State.AUDITING, State.COMPLETED,
    ), start=1):
        transition(session, state, version)
        assert session.state == state and session.state_version == version + 1


@pytest.mark.parametrize("initial,target", [
    (State.CREATED, State.COMPLETED),
    (State.VERIFYING, State.GENERATING),
    (State.CANCELLED, State.PLANNING),
    (State.COMPLETED, State.CANCELLED),
    (State.COMPLETED, State.NEEDS_REVISION),
])
def test_invalid_transition(initial, target):
    session = ResearchSession(state=initial, state_version=1)
    with pytest.raises(Conflict, match="INVALID_TRANSITION"):
        transition(session, target, 1)
    assert session.state_version == 1 and session.state == initial


def test_stale_revision():
    session = ResearchSession(state="CREATED", state_version=1)
    with pytest.raises(Conflict, match="STALE_REVISION"):
        transition(session, State.PLANNING, 2)


def test_defaults_and_bounded_backoff():
    assert ExecutionLimits().model_dump() == {
        "max_subquestions": 5, "max_search_queries": 10, "max_processed_papers": 20,
        "max_candidate_claims": 30, "max_retrieval_retry_rounds": 2,
        "max_report_repair_passes": 2, "max_llm_calls": 80,
        "call_timeout_seconds": 60, "active_deadline_seconds": 1200,
    }
    for attempt in range(1, 101):
        ceiling = min(60, 2 ** attempt)
        assert ceiling / 2 <= retry_delay(attempt).total_seconds() <= ceiling
