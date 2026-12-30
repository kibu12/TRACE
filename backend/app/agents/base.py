from typing import Annotated, Generic, Literal, Self, TypeVar
from uuid import UUID

from pydantic import BaseModel, Field, PositiveInt, model_validator

from app.llm.base import CallMetadata, Contract
from app.llm.errors import ErrorCode

Output = TypeVar("Output", bound=BaseModel)
AgentStatus = Literal["ok", "needs_input", "partial", "error"]
Label = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]


class AgentFailure(Contract):
    code: ErrorCode
    recoverable: bool


class AgentResult(Contract, Generic[Output]):
    schema_version: Literal["1.0"]
    run_id: UUID
    session_id: UUID
    input_revision: PositiveInt
    agent_name: Label
    agent_version: Label
    model_id: Label
    prompt_version: Label
    status: AgentStatus
    output: Output | None
    warnings: list[Label]
    error: AgentFailure | None = None
    calls: list[CallMetadata] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_outcome(self) -> Self:
        if (self.status in ("ok", "partial")) != (self.output is not None):
            raise ValueError("Only successful or partial results contain output")
        if (self.status == "error") != (self.error is not None):
            raise ValueError("Error status requires an error and only that status permits one")
        if self.status in ("needs_input", "partial") and not self.warnings:
            raise ValueError("Missing explanation")
        return self
