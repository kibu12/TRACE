"""Session-specific source snapshots and immutable, addressable evidence text."""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    CheckConstraint, Computed, DateTime, ForeignKey, Index, String, Text, UniqueConstraint, func,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class EvidenceRow:
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Document(EvidenceRow, Base):
    __tablename__ = "documents"
    __table_args__ = (UniqueConstraint("provider", "paper_key", name="uq_document_identity"),)

    provider: Mapped[str] = mapped_column(String(80))
    paper_key: Mapped[str] = mapped_column(String(512))


class SessionDocument(EvidenceRow, Base):
    """Do not expose another session's versions, even for the same paper."""

    __tablename__ = "session_documents"
    __table_args__ = (
        UniqueConstraint("session_id", "document_id", name="uq_session_document"),
        CheckConstraint("jsonb_array_length(snapshots) > 0", name="ck_has_snapshot"),
    )

    session_id: Mapped[UUID] = mapped_column(ForeignKey("research_sessions.id"))
    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id"), index=True)
    snapshots: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)


class DocumentVersion(EvidenceRow, Base):
    __tablename__ = "document_versions"
    __table_args__ = (
        UniqueConstraint("membership_id", "kind", "fingerprint", "parser_version",
                         name="uq_evidence_version"),
        CheckConstraint("kind IN ('abstract', 'full_text')", name="ck_text_kind"),
    )

    membership_id: Mapped[UUID] = mapped_column(ForeignKey("session_documents.id"))
    kind: Mapped[str] = mapped_column(String(16))
    fingerprint: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str | None] = mapped_column(Text)
    parser_version: Mapped[str] = mapped_column(Text)
    retrieved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source: Mapped[dict[str, Any]] = mapped_column(JSONB)
    pages: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    extracted_text: Mapped[str] = mapped_column(Text)
    failures: Mapped[list[str]] = mapped_column(JSONB)


class Passage(EvidenceRow, Base):
    __tablename__ = "passages"
    __table_args__ = (
        UniqueConstraint("version_id", "ordinal", name="uq_passage_location"),
        CheckConstraint("ordinal >= 0 AND start_offset >= 0 AND end_offset > start_offset "
                        "AND end_offset - start_offset = char_length(text)", name="ck_passage_span"),
        Index("ix_passages_search", "search", postgresql_using="gin"),
    )

    version_id: Mapped[UUID] = mapped_column(ForeignKey("document_versions.id"))
    ordinal: Mapped[int]
    text: Mapped[str] = mapped_column(Text)
    start_offset: Mapped[int]
    end_offset: Mapped[int]
    page_start: Mapped[int | None]
    page_end: Mapped[int | None]
    sections: Mapped[list[str]] = mapped_column(JSONB)
    search: Mapped[Any] = mapped_column(
        TSVECTOR, Computed("to_tsvector('english'::regconfig, text)", persisted=True),
    )


class EmbeddingIndex(EvidenceRow, Base):
    __tablename__ = "embedding_indexes"
    __table_args__ = (CheckConstraint("dimensions = 768", name="ck_index_dimension"),)

    index_version: Mapped[str] = mapped_column(Text, unique=True)
    provider: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    digest: Mapped[str] = mapped_column(Text)
    dimensions: Mapped[int]
    preprocessing_version: Mapped[str] = mapped_column(Text)


class PassageEmbedding(EvidenceRow, Base):
    __tablename__ = "passage_embeddings"
    __table_args__ = (
        UniqueConstraint("passage_id", "index_id", name="uq_passage_embedding"),
        CheckConstraint("public.vector_norm(embedding) > 0", name="ck_nonzero_embedding"),
    )

    passage_id: Mapped[UUID] = mapped_column(ForeignKey("passages.id"))
    index_id: Mapped[UUID] = mapped_column(ForeignKey("embedding_indexes.id"), index=True)
    embedding: Mapped[list[float]] = mapped_column(Vector(768))


class RetrievalRun(EvidenceRow, Base):
    __tablename__ = "retrieval_runs"

    session_id: Mapped[UUID] = mapped_column(ForeignKey("research_sessions.id"), index=True)
    input_revision: Mapped[int]
    question: Mapped[str] = mapped_column(Text)
    plan: Mapped[dict[str, Any]] = mapped_column(JSONB)
    result: Mapped[dict[str, Any]] = mapped_column(JSONB)
