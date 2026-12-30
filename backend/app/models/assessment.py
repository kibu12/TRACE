"""Immutable machine assessments. Approval and workflow state are outside this module."""

from typing import Any
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.evidence import EvidenceRow


class VerificationRun(EvidenceRow, Base):
    __tablename__ = "verification_runs"
    __table_args__ = (
        UniqueConstraint("session_id", "execution_id", name="uq_verification_execution"),
        CheckConstraint("operation IN ('extract','verify','compare') AND input_revision > 0",
                        name="ck_verification_operation"),
        CheckConstraint("(operation = 'extract') = (retrieval_run_id IS NOT NULL)",
                        name="ck_verification_origin"),
    )

    session_id: Mapped[UUID] = mapped_column(ForeignKey("research_sessions.id"))
    execution_id: Mapped[UUID]
    request_hash: Mapped[str]
    input_revision: Mapped[int]
    operation: Mapped[str]
    retrieval_run_id: Mapped[UUID | None] = mapped_column(ForeignKey("retrieval_runs.id"), index=True)
    model_id: Mapped[str]
    prompt_version: Mapped[str]
    result: Mapped[dict[str, Any]] = mapped_column(JSONB)


class Claim(EvidenceRow, Base):
    __tablename__ = "claims"

    session_id: Mapped[UUID] = mapped_column(ForeignKey("research_sessions.id"), index=True)
    subquestion: Mapped[str] = mapped_column(Text)


class ClaimVersion(EvidenceRow, Base):
    __tablename__ = "claim_versions"
    __table_args__ = (
        UniqueConstraint("claim_id", "version", name="uq_claim_revision"),
        CheckConstraint("version > 0 AND char_length(claim_text) > 0", name="ck_claim_content"),
    )

    claim_id: Mapped[UUID] = mapped_column(ForeignKey("claims.id"))
    version: Mapped[int]
    fingerprint: Mapped[str] = mapped_column(index=True)
    claim_text: Mapped[str] = mapped_column(Text)
    draft: Mapped[dict[str, Any]] = mapped_column(JSONB)


class ClaimSource(EvidenceRow, Base):
    """An identical assertion may originate from multiple independent sources."""

    __tablename__ = "claim_sources"
    __table_args__ = (
        UniqueConstraint("run_id", "claim_version_id", "passage_id", "span_start",
                         name="uq_claim_source"),
        CheckConstraint("subquestion_id > 0 AND span_start >= 0 AND span_end > span_start",
                        name="ck_claim_source_span"),
    )

    run_id: Mapped[UUID] = mapped_column(ForeignKey("verification_runs.id"))
    claim_version_id: Mapped[UUID] = mapped_column(ForeignKey("claim_versions.id"), index=True)
    passage_id: Mapped[UUID] = mapped_column(ForeignKey("passages.id"), index=True)
    subquestion_id: Mapped[int]
    span_start: Mapped[int]
    span_end: Mapped[int]
    quote: Mapped[str] = mapped_column(Text)


class EvidenceLink(EvidenceRow, Base):
    __tablename__ = "evidence_links"
    __table_args__ = (
        CheckConstraint(
            "verification_label IN ('SUPPORTED','CONTRADICTED','INSUFFICIENT_EVIDENCE')",
            name="ck_verification_label",
        ),
        CheckConstraint(
            "(verification_label = 'INSUFFICIENT_EVIDENCE' AND quote IS NULL "
            "AND span_start IS NULL AND span_end IS NULL) OR (quote IS NOT NULL "
            "AND span_start IS NOT NULL AND span_end IS NOT NULL "
            "AND span_start >= 0 AND span_end > span_start)", name="ck_link_span",
        ),
    )

    run_id: Mapped[UUID] = mapped_column(ForeignKey("verification_runs.id"), unique=True)
    claim_version_id: Mapped[UUID] = mapped_column(ForeignKey("claim_versions.id"), index=True)
    passage_id: Mapped[UUID] = mapped_column(ForeignKey("passages.id"), index=True)
    verification_label: Mapped[str]
    span_start: Mapped[int | None]
    span_end: Mapped[int | None]
    quote: Mapped[str | None] = mapped_column(Text)
    concise_justification: Mapped[str]
    study_context: Mapped[dict[str, Any]] = mapped_column(JSONB)
    review_flags: Mapped[list[str]] = mapped_column(JSONB)


class ConflictAssessment(EvidenceRow, Base):
    __tablename__ = "conflict_assessments"
    __table_args__ = (
        CheckConstraint("left_link_id <> right_link_id", name="ck_distinct_links"),
        CheckConstraint(
            "conflict_label IN ('POTENTIAL_CONTRADICTION','CONTEXTUAL_DIFFERENCE',"
            "'UNRESOLVED','NO_CONFLICT')", name="ck_conflict_label",
        ),
    )

    run_id: Mapped[UUID] = mapped_column(ForeignKey("verification_runs.id"), unique=True)
    left_link_id: Mapped[UUID] = mapped_column(ForeignKey("evidence_links.id"), index=True)
    right_link_id: Mapped[UUID] = mapped_column(ForeignKey("evidence_links.id"), index=True)
    conflict_label: Mapped[str]
    comparison_basis: Mapped[str]
    concise_justification: Mapped[str]
    review_flags: Mapped[list[str]] = mapped_column(JSONB)
