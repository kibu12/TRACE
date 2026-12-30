import json
import re
import unicodedata
from datetime import date
from typing import Annotated, Self
from uuid import uuid4

from pydantic import Field, JsonValue, PositiveInt, TypeAdapter, field_validator, model_validator

from app.agents.base import AgentFailure, AgentResult, AgentStatus, Label
from app.llm.base import CallMetadata, Contract, ModelSession, decode_json
from app.llm.errors import ErrorCode, LLMError
from app.prompts import planner_v1 as prompt

Text = Annotated[str, Field(min_length=1, max_length=500, pattern=r"\S")]
MAX_SUBQUESTIONS = 5
MAX_QUERIES = 10


class DateFilters(Contract):
    start_date: date | None = None
    end_date: date | None = None

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def iso_date(cls, value: object) -> object:
        if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return date.fromisoformat(value)
        return value

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError("Date filters are reversed")
        return self


class PlanningInput(Contract):
    input_revision: PositiveInt
    question: str = Field(max_length=2000)
    scope: dict[str, JsonValue] = Field(default_factory=dict)
    filters: DateFilters = DateFilters()


def _distinct(items: list[str]) -> None:
    # Detect case, punctuation, word-order and Unicode variants without rewriting output.
    seen: set[tuple[str, ...]] = set()
    for item in items:
        words = re.findall(r"\w+", unicodedata.normalize("NFKC", item).casefold())
        key = tuple(sorted(words))
        if not key or key in seen:
            raise ValueError("Empty or redundant item")
        seen.add(key)


def _check_text(text: str) -> None:
    if re.search(
        r"https?://|\b10\.\d{4,9}/|\[\d+(?:,\s*\d+)*\]|\bet al\.|</?think>|"
        r"\b(?:private reasoning|chain of thought|findings|results)\s*:",
        text, re.IGNORECASE,
    ):
        raise ValueError("Unsupported reference, result or reasoning trace")


class ResearchPlan(Contract):
    objective: Text
    subquestions: list[Text] = Field(min_length=1, max_length=MAX_SUBQUESTIONS)
    search_queries: list[Text] = Field(min_length=1, max_length=MAX_QUERIES)
    filters: DateFilters
    evidence_requirements: list[Text] = Field(min_length=1, max_length=20)
    stopping_rules: list[Text] = Field(min_length=1, max_length=10)

    @model_validator(mode="after")
    def validate_items(self) -> Self:
        _distinct(self.subquestions)
        _distinct(self.search_queries)
        if any(not question.rstrip().endswith(("?", "？", "؟")) for question in self.subquestions):
            raise ValueError("Each subquestion must be a question")
        for item in (
            self.objective, *self.subquestions, *self.search_queries,
            *self.evidence_requirements, *self.stopping_rules,
        ):
            _check_text(item)
        return self


class _Clarification(Contract):
    clarification: Label


def _has_scope(value: JsonValue) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        return any(_has_scope(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_scope(item) for item in value)
    return value is not None


class PlanningAgent:
    def __init__(self, session: ModelSession, *, use_json_schema: bool = False):
        self.session = session
        self.use_json_schema = use_json_schema

    def run(self, task: PlanningInput) -> AgentResult[ResearchPlan]:
        calls: list[CallMetadata] = []
        run_id = uuid4()

        def result(
            status: AgentStatus, plan: ResearchPlan | None = None, warning: str | None = None,
            failure: AgentFailure | None = None,
        ) -> AgentResult[ResearchPlan]:
            return AgentResult[ResearchPlan](
                schema_version="1.0", run_id=run_id, session_id=self.session.session_id,
                input_revision=task.input_revision, agent_name="research_planner",
                agent_version="1.0", model_id=self.session.provider.model_id,
                prompt_version=prompt.STRUCTURED_VERSION if self.use_json_schema else prompt.VERSION,
                status=status, output=plan,
                warnings=[warning] if warning else [], error=failure, calls=calls,
            )

        if not task.question.strip():
            return result("needs_input", warning="Provide a research question.")
        if not _has_scope(task.scope):
            return result("needs_input", warning="Specify the research domain or scope.")

        limits = self.session.limits
        questions = min(limits.max_subquestions, MAX_SUBQUESTIONS)
        queries = min(limits.max_search_queries, MAX_QUERIES)
        data = {
            **task.model_dump(mode="json"),
            "max_subquestions": questions, "max_search_queries": queries,
        }
        schema = None
        system = prompt.SYSTEM
        if self.use_json_schema:
            # Retain both valid response shapes when the runtime supports constrained decoding.
            schema = TypeAdapter(ResearchPlan | _Clarification).json_schema()
            system = prompt.STRUCTURED
        else:
            data["plan_schema"] = ResearchPlan.model_json_schema()
        user = json.dumps(data, allow_nan=False)
        for repair in (False, True):
            try:
                response = self.session.generate(
                    system + (prompt.REPAIR if repair else ""), user, retry=not repair,
                    on_metadata=calls.append,
                    response_schema=schema, temperature=0 if self.use_json_schema else None,
                )
            except LLMError as exc:
                return result("error", failure=AgentFailure(code=exc.code, recoverable=exc.retryable))

            try:
                data = decode_json(response.content)
                if isinstance(data, dict) and "clarification" in data:
                    message = _Clarification.model_validate(data).clarification
                    _check_text(message)
                    if not message.rstrip().endswith(("?", "？", "؟")):
                        raise ValueError("Expected a clarification question")
                    return result("needs_input", warning=message)
                plan = ResearchPlan.model_validate(data)
                if plan.filters != task.filters:
                    raise ValueError("Changed date filters")
                if len(plan.subquestions) > questions or len(plan.search_queries) > queries:
                    raise ValueError("Session item limit exceeded")
            except (ValueError, RecursionError):
                # Regenerate from the original data without forwarding untrusted output.
                continue
            return result("ok", plan, "Plan validated after one repair." if repair else None)

        return result("error", failure=AgentFailure(code=ErrorCode.INVALID_OUTPUT, recoverable=True))
