from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.agents.base import AgentResult
from app.llm.base import Contract


class Output(Contract):
    objective: str


@pytest.fixture
def envelope():
    return {
        "schema_version": "1.0", "run_id": uuid4(), "session_id": uuid4(), "input_revision": 1,
        "agent_name": "test", "agent_version": "test-v2", "model_id": "offline",
        "prompt_version": "prompt-v3", "status": "ok",
        "output": {"objective": "Compare observations."}, "warnings": [],
    }


def test_contract_round_trip(envelope):
    result = AgentResult[Output].model_validate(envelope)
    assert isinstance(result.output, Output)
    assert result.agent_version == "test-v2" and result.prompt_version == "prompt-v3"
    assert AgentResult[Output].model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize("field,value", [
    ("run_id", "invalid"), ("session_id", "invalid"), ("status", "done"),
    ("status", "needs_input"), ("status", "error"), ("status", "partial"),
    ("input_revision", "1"), ("input_revision", 0), ("output", {"objective": 42}),
    ("output", None), ("warnings", "warning"), ("extra", "unexpected"),
])
def test_reject_invalid_envelope(envelope, field, value):
    with pytest.raises(ValidationError):
        AgentResult[Output].model_validate({**envelope, field: value})


def test_missing_fields(envelope):
    for field in envelope:
        with pytest.raises(ValidationError):
            AgentResult[Output].model_validate({k: v for k, v in envelope.items() if k != field})


def test_partial_requires_valid_output_and_explanation(envelope):
    result = AgentResult[Output](**{**envelope, "status": "partial", "warnings": ["Limited scope"]})
    assert result.output.objective == "Compare observations."
