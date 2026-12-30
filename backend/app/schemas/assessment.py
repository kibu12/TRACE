"""Private, versioned machine output boundaries. Only the service assigns identifiers."""

import re
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, Field, PositiveInt, model_validator

from app.llm.base import Contract


def _safe(value: str) -> str:
    if re.search(r"[\x00\ud800-\udfff]|</?think>|<\|(?:start_header_id|eot_id)\|>", value, re.I):
        raise ValueError("Invalid machine output")
    return value


Detail = Annotated[str, Field(min_length=1, max_length=500, pattern=r"\S"), AfterValidator(_safe)]
Quote = Annotated[str, Field(min_length=1, max_length=8000, pattern=r"\S"), AfterValidator(_safe)]
VerificationLabel = Literal["SUPPORTED", "CONTRADICTED", "INSUFFICIENT_EVIDENCE"]
ConflictLabel = Literal[
    "POTENTIAL_CONTRADICTION", "CONTEXTUAL_DIFFERENCE", "UNRESOLVED", "NO_CONFLICT",
]


class StudyContext(Contract):
    population: Detail | None = None
    methodology: Detail | None = None
    definition: Detail | None = None
    conditions: Detail | None = None
    time_period: Detail | None = None
    outcome: Detail | None = None
    comparator: Detail | None = None
    intervention: Detail | None = None


class ClaimDraft(Contract):
    claim_text: Detail
    quote: Quote
    kind: Literal["REPORTED_FINDING", "INTERPRETATION"]
    study_context: StudyContext
    qualifiers: list[Detail] = Field(default_factory=list, max_length=12)
    warnings: list[Detail] = Field(default_factory=list, max_length=8)


class Extraction(Contract):
    claims: list[ClaimDraft] = Field(max_length=30)


class Assessment(Contract):
    verification_label: VerificationLabel
    quote: Quote | None
    concise_justification: Detail
    study_context: StudyContext
    review_flags: list[Detail] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def evidence_required(self) -> Self:
        if self.quote is None and self.verification_label != "INSUFFICIENT_EVIDENCE":
            raise ValueError("A decisive label requires exact evidence")
        return self


class Finding(Contract):
    claim: Detail
    passage: str = Field(min_length=1, repr=False)
    assessment: Assessment


class Comparison(Contract):
    conflict_label: ConflictLabel
    comparison_basis: Detail
    concise_justification: Detail
    review_flags: list[Detail] = Field(default_factory=list, max_length=8)


def locate(passage: str, quote: str | None) -> tuple[int | None, int | None]:
    """Resolve one unambiguous verbatim span in Python Unicode character offsets."""
    if quote is None:
        return None, None
    start = passage.find(quote)
    if not quote.strip() or start == -1 or passage.find(quote, start + 1) != -1:
        raise ValueError("Missing or ambiguous quotation")
    return start, start + len(quote)


class ClaimRecord(ClaimDraft):
    claim_id: UUID
    claim_version_id: UUID
    version: PositiveInt
    subquestion_id: PositiveInt
    subquestion: Detail
    passage_id: UUID
    source_span_start: int = Field(ge=0)
    source_span_end: PositiveInt


class Claims(Contract):
    retrieval_run_id: UUID
    claims: list[ClaimRecord]


class EvidenceRecord(Assessment):
    evidence_link_id: UUID
    claim_version_id: UUID
    passage_id: UUID
    evidence_span_start: int | None
    evidence_span_end: int | None
    verifier_model_id: Detail
    prompt_version: Detail
    verifier_run_id: UUID


class ConflictRecord(Comparison):
    assessment_id: UUID
    left_link_id: UUID
    right_link_id: UUID
    verifier_run_id: UUID
