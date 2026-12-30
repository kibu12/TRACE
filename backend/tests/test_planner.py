import json
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.agents.planner import DateFilters, PlanningAgent, PlanningInput
from app.core.config import ExecutionLimits
from app.llm.base import CallMetadata, ModelRequest, ModelResponse, ModelSession, Usage
from app.llm.errors import ErrorCode, LLMError


class ScriptedProvider:
    model_id = "offline-test"

    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests: list[ModelRequest] = []

    def generate(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        item = next(self.responses)
        if isinstance(item, ErrorCode):
            raise LLMError(item)
        return ModelResponse(
            content=item if isinstance(item, str) else json.dumps(item),
            metadata=CallMetadata(request_id=str(len(self.requests)), usage=Usage(prompt_tokens=4)),
        )


def agent(*responses, calls=8, seconds=60, clock=lambda: 0.0, **limits):
    session = ModelSession(
        uuid4(), ScriptedProvider(responses), ExecutionLimits(**limits),
        remaining_calls=calls, remaining_seconds=seconds, clock=clock, sleep=lambda _: None,
    )
    return PlanningAgent(session)


@pytest.fixture
def task():
    return PlanningInput(
        input_revision=2, question="How does canopy cover affect street temperature?",
        scope={"domain": "urban climate", " x": " first ", "x": "second"},
    )


@pytest.fixture
def plan():
    return {
        "objective": "Compare street temperatures at different levels of canopy cover.",
        "subquestions": ["How does daytime temperature vary with canopy cover?"],
        "search_queries": ["street tree canopy daytime temperature"],
        "filters": {"start_date": None, "end_date": None},
        "evidence_requirements": ["Matched street measurements with canopy percentages"],
        "stopping_rules": ["Stop when the paper budget is exhausted."],
    }


def test_normal_plan_and_versions(task, plan):
    planner = agent(plan)
    result = planner.run(task)
    assert result.status == "ok" and result.output.model_dump(mode="json") == plan
    assert result.input_revision == 2 and result.session_id == planner.session.session_id
    assert result.agent_version == "1.0" and result.prompt_version == "planner.v1"
    assert result.model_id == "offline-test" and result.warnings == []
    assert result.calls[0].usage.total_tokens is None
    assert planner.session.remaining_calls == 7


def test_complex_decomposition_at_hard_caps(plan):
    task = PlanningInput(
        input_revision=3, question="How do canopy effects vary across seasons and times of day?",
        scope={"domain": "urban climate"}, filters=DateFilters(start_date="2019-01-01"),
    )
    plan["filters"] = task.filters.model_dump(mode="json")
    plan["subquestions"] = [
        f"How does shade affect temperature in {season}?"
        for season in ("spring", "summer", "autumn", "winter", "the wet season")
    ]
    plan["search_queries"] = [
        f"{period} {season} canopy temperature"
        for period in ("day", "night")
        for season in ("spring", "summer", "autumn", "winter", "wet season")
    ]
    planner = agent(plan, max_subquestions=9, max_search_queries=14)
    result = planner.run(task)
    assert result.status == "ok" and result.output.filters == task.filters
    assert len(result.output.subquestions) == 5 and len(result.output.search_queries) == 10
    data = json.loads(planner.session.provider.requests[0].user)
    assert (data["max_subquestions"], data["max_search_queries"]) == (5, 10)


@pytest.mark.parametrize("question,scope", [
    ("", {"domain": "climate"}), ("  ", {"domain": "climate"}),
    ("Which factors matter?", {}), ("Which factors matter?", {"domain": "   ", "regions": []}),
])
def test_needs_input_without_spending_calls(question, scope):
    planner = agent()
    result = planner.run(PlanningInput(input_revision=1, question=question, scope=scope))
    assert result.status == "needs_input" and result.output is None and result.warnings
    assert not planner.session.provider.requests


def test_essential_details_missing_even_with_scope(task):
    result = agent({"clarification": "Which city should the comparison cover?"}).run(task)
    assert result.status == "needs_input" and "city" in result.warnings[0]


@pytest.mark.parametrize("patch", [
    {"subquestions": [f"What is effect {i}?" for i in range(6)]},
    {"search_queries": [f"temperature {i}" for i in range(11)]},
    {"subquestions": ["Which temperatures?", " WHICH temperatures?"]},
    {"search_queries": ["tree shade", "Shade TREE!"]},
    {"search_queries": ["tree shade", "tree shade"]},
    {"search_queries": []}, {"subquestions": ["measure temperature"]},
    {"filters": {"start_date": "1900-01-01"}}, {"objective": 7},
    {"evidence_requirements": ["See 10.1234/fake"]}, {"reasoning": "unexpected"},
    {"objective": "  "}, {"papers": ["unsupported"]}, {"stopping_rules": [False]},
])
def test_invalid_plans_never_pass_through(task, plan, patch):
    bad = {**plan, **patch}
    planner = agent(bad, bad)
    result = planner.run(task)
    assert result.status == "error" and result.output is None
    assert result.error.code == ErrorCode.INVALID_OUTPUT and result.error.recoverable
    assert len(planner.session.provider.requests) == 2


@pytest.mark.parametrize("field,limit,extra", [
    ("subquestions", "max_subquestions", "How do results vary at night?"),
    ("search_queries", "max_search_queries", "night urban vegetation temperature"),
])
def test_tighter_session_limits_require_repair(task, plan, field, limit, extra):
    over_limit = {**plan, field: [*plan[field], extra]}
    result = agent(over_limit, plan, **{limit: 1}).run(task)
    assert result.status == "ok" and len(result.calls) == 2
    assert getattr(result.output, field) == plan[field]


@pytest.mark.parametrize("bad", [
    "not json", "[]", '{"objective":"x","objective":"y"}', '{"x": NaN}', "{}",
])
def test_one_repair_counts_usage_and_never_echoes_invalid_output(task, plan, bad):
    planner = agent(bad, plan, calls=2)
    result = planner.run(task)
    assert result.status == "ok" and result.warnings and planner.session.remaining_calls == 0
    assert [c.request_id for c in result.calls] == ["1", "2"]
    assert [c.usage.prompt_tokens for c in result.calls] == [4, 4]
    first, second = planner.session.provider.requests
    assert first.user == second.user and first.system != second.system


def test_no_third_request_after_bad_repair(task, plan):
    planner = agent("bad", "{", plan)
    result = planner.run(task)
    assert result.error.code == ErrorCode.INVALID_OUTPUT
    assert result.error.recoverable and len(result.calls) == 2


def test_budget_shared_across_runs_and_repairs(task, plan):
    planner = agent(plan, "bad", max_llm_calls=2)
    assert planner.run(task).status == "ok"
    assert planner.run(task).error.code == ErrorCode.CALL_LIMIT
    assert planner.run(task).error.code == ErrorCode.CALL_LIMIT
    assert len(planner.session.provider.requests) == 2


def test_retry_consumes_budget_and_caps_timeout(task, plan):
    planner = agent(ErrorCode.NETWORK, plan, calls=2, seconds=4, call_timeout_seconds=3)
    result = planner.run(task)
    assert result.status == "ok" and planner.session.remaining_calls == 0
    assert [r.timeout_seconds for r in planner.session.provider.requests] == [3, 3]


@pytest.mark.parametrize("code,count", [
    (ErrorCode.TIMEOUT, 2), (ErrorCode.RATE_LIMIT, 2), (ErrorCode.UNAVAILABLE, 2),
    (ErrorCode.AUTHENTICATION, 1), (ErrorCode.NOT_CONFIGURED, 1),
    (ErrorCode.MALFORMED_RESPONSE, 1), (ErrorCode.REJECTED, 1),
])
def test_bounded_provider_failures(task, code, count):
    planner = agent(code, code)
    result = planner.run(task)
    assert result.status == "error" and result.error.code == code
    assert len(planner.session.provider.requests) == count


def test_repair_is_never_retried(task):
    planner = agent("bad", ErrorCode.TIMEOUT)
    assert planner.run(task).error.code == ErrorCode.TIMEOUT
    assert len(planner.session.provider.requests) == 2


def test_no_calls_or_time(task):
    assert agent(calls=0).run(task).error.code == ErrorCode.CALL_LIMIT
    assert agent(seconds=0).run(task).error.code == ErrorCode.DEADLINE


def test_reject_late_result(task, plan):
    ticks = iter([0, 1, 3])
    planner = agent(plan, seconds=2, clock=lambda: next(ticks))
    assert planner.run(task).error.code == ErrorCode.DEADLINE
    assert planner.session.provider.requests[0].timeout_seconds == 1


def test_reject_invalid_input_dates():
    with pytest.raises(ValidationError):
        DateFilters(start_date="2022-02-01", end_date="2021-01-01")
    with pytest.raises(ValidationError):
        DateFilters(start_date=123)
