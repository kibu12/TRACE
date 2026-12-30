"""Short transactions for a session's evidence. No network or parsing under row locks."""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import (
    Document, DocumentVersion, EmbeddingIndex, Passage, PassageEmbedding, ResearchSession,
    SessionDocument,
)
from app.retrieval.contracts import EmbeddingSpec, Extraction, Paper, RetrievalError
from app.retrieval.identity import match, provider_key
from app.retrieval.passages import CHUNK_VERSION, chunk
from app.retrieval.results import Source, VersionRef


@dataclass(frozen=True)
class Context:
    session_id: UUID
    owner: str
    revision: int

    def check(self, db: Session, *, lock: bool = False) -> ResearchSession:
        query = select(ResearchSession).where(
            ResearchSession.id == self.session_id, ResearchSession.owner_subject == self.owner,
        )
        session = db.scalar(query.with_for_update() if lock else query)
        if session is None:
            raise RetrievalError("session_not_found")
        if session.state_version != self.revision:
            raise RetrievalError("stale_revision")
        if session.cancel_requested or session.state in ("CANCELLED", "COMPLETED"):
            raise RetrievalError("session_closed")
        return session


def _papers(row: SessionDocument) -> list[Paper]:
    return [Paper.model_validate_json(json.dumps(item)) for item in row.snapshots]


def register(
    db: Session, ctx: Context, paper: Paper, cap: int,
) -> tuple[UUID | None, str | None]:
    ctx.check(db, lock=True)
    rows = db.scalars(select(SessionDocument).filter_by(session_id=ctx.session_id)).all()
    existing = {row.id: row for row in rows}
    key, warning = match(paper, {row.id: _papers(row) for row in rows})
    snapshot = paper.model_dump(mode="json")
    if key is not None:
        row = existing[key]
        if snapshot not in row.snapshots:
            row.snapshots = [*row.snapshots, snapshot]
        return key, warning
    if len(rows) >= cap:
        return None, "session_paper_limit"

    provider, paper_key = provider_key(paper.provider, paper.paper_id)
    if not paper_key or len(paper_key) > 512 or len(provider) > 80:
        raise RetrievalError("invalid_paper_identifier")
    identity = dict(provider=provider, paper_key=paper_key)
    db.execute(insert(Document).values(**identity).on_conflict_do_nothing())
    doc_id = db.execute(select(Document.id).filter_by(**identity)).scalar_one()
    membership = SessionDocument(session_id=ctx.session_id, document_id=doc_id, snapshots=[snapshot])
    db.add(membership)
    db.flush()
    return membership.id, warning


@dataclass(frozen=True)
class Content:
    kind: Literal["abstract", "full_text"]
    fingerprint: str
    retrieved_at: datetime
    extraction: Extraction
    storage_key: str | None = None


def save_version(db: Session, ctx: Context, membership: UUID, paper: Paper, content: Content) -> None:
    ctx.check(db, lock=True)
    row = db.scalar(select(SessionDocument).filter_by(id=membership, session_id=ctx.session_id))
    if row is None or paper.model_dump(mode="json") not in row.snapshots:
        raise RetrievalError("foreign_source")
    extraction = content.extraction
    identity = dict(
        membership_id=membership, kind=content.kind, fingerprint=content.fingerprint,
        parser_version=f"{extraction.parser_version}/{CHUNK_VERSION}",
    )
    if db.scalar(select(DocumentVersion.id).filter_by(**identity)):
        return
    text, spans = chunk(extraction.pages, abstract=content.kind == "abstract")
    version = DocumentVersion(
        **identity, source=paper.model_dump(mode="json"), storage_key=content.storage_key,
        pages=[page.model_dump() for page in extraction.pages], extracted_text=text,
        failures=extraction.failures, retrieved_at=content.retrieved_at,
    )
    db.add(version)
    db.flush()
    for ordinal, span in enumerate(spans):
        db.add(Passage(
            version_id=version.id, ordinal=ordinal, text=text[span.start:span.end],
            start_offset=span.start, end_offset=span.end, page_start=span.page_start,
            page_end=span.page_end, sections=span.sections,
        ))


def catalog(db: Session, session_id: UUID) -> list[Source]:
    # Read large snapshots only once per member. Selecting entire version rows
    # per passage would repeatedly transfer all raw and normalized PDF pages.
    members = db.scalars(
        select(SessionDocument).where(SessionDocument.session_id == session_id)
        .order_by(SessionDocument.created_at, SessionDocument.id)
    )
    sources = {
        member.id: Source(
            document_id=member.document_id, snapshots=_papers(member), versions=[],
        )
        for member in members
    }
    rows = db.execute(
        select(DocumentVersion.membership_id, DocumentVersion.id, DocumentVersion.kind,
               DocumentVersion.parser_version, DocumentVersion.fingerprint, Passage.id)
        .outerjoin(Passage, Passage.version_id == DocumentVersion.id)
        .where(DocumentVersion.membership_id.in_(sources.keys()))
        .order_by(DocumentVersion.created_at, DocumentVersion.id, Passage.ordinal)
    )
    versions: dict[UUID, VersionRef] = {}
    for member_id, vid, kind, parser, fingerprint, pid in rows:
        if vid not in versions:
            versions[vid] = VersionRef(
                version_id=vid, kind=kind, parser_version=parser,
                fingerprint=fingerprint, passage_ids=[],
            )
            sources[member_id].versions.append(versions[vid])
        if pid is not None:
            versions[vid].passage_ids.append(pid)
    return list(sources.values())


def index_for(db: Session, spec: EmbeddingSpec) -> UUID:
    db.execute(insert(EmbeddingIndex).values(**spec.model_dump()).on_conflict_do_nothing())
    row = db.execute(select(EmbeddingIndex).filter_by(index_version=spec.index_version)).scalar_one()
    if any(getattr(row, k) != v for k, v in spec.model_dump().items()):
        raise RetrievalError("incompatible_embedding_index")
    return row.id


def passages(session_id: UUID):
    return (
        select(Passage.id, Passage.text)
        .join(DocumentVersion, Passage.version_id == DocumentVersion.id)
        .join(SessionDocument, DocumentVersion.membership_id == SessionDocument.id)
        .where(SessionDocument.session_id == session_id)
    )


def store_vectors(
    db: Session, ctx: Context, spec: EmbeddingSpec, ids: list[UUID], vectors: list[list[float]],
) -> None:
    ctx.check(db, lock=True)
    index_id = index_for(db, spec)
    owned = db.execute(passages(ctx.session_id).where(Passage.id.in_(ids))).scalars()
    if set(owned) != set(ids):
        raise RetrievalError("foreign_passage")
    rows = [
        dict(index_id=index_id, passage_id=pid, embedding=vector)
        for pid, vector in zip(ids, vectors, strict=True)
    ]
    db.execute(insert(PassageEmbedding).values(rows).on_conflict_do_nothing())
