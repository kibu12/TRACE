"""Exact, session-filtered candidate lists and reciprocal rank fusion."""

import re
from uuid import UUID

from pgvector.sqlalchemy import Vector
from sqlalchemy import bindparam, func
from sqlalchemy.orm import Session

from app.models import Document, DocumentVersion, Passage, PassageEmbedding, SessionDocument
from app.retrieval.corpus import passages
from app.retrieval.results import Coverage, Hit


def fuse(lexical: list[UUID], semantic: list[UUID]) -> list[tuple[UUID, float]]:
    """One vote per ranking. Equal scores keep first appearance in stable SQL order."""
    scores: dict[UUID, float] = {}
    for ids in (lexical, semantic):
        for rank, pid in enumerate(ids, 1):
            scores[pid] = scores.get(pid, 0.0) + 1 / (60 + rank)
    return sorted(scores.items(), key=lambda pair: -pair[1])


def rank(
    db: Session, session_id: UUID, question: str, index_id: UUID | None,
    vector: list[float] | None, *, top_k: int = 5,
) -> Coverage:
    base = (
        passages(session_id).with_only_columns(Passage.id, DocumentVersion.id, Document.id)
        .join(Document, Document.id == SessionDocument.document_id)
    )
    stable = (Document.provider, Document.paper_key, DocumentVersion.kind,
              DocumentVersion.fingerprint, DocumentVersion.parser_version, Passage.ordinal)
    terms = " OR ".join(re.findall(r"\w+", question))
    query = func.websearch_to_tsquery("english", terms)
    lexical = db.execute(
        base.where(Passage.search.bool_op("@@")(query))
        .order_by(func.ts_rank_cd(Passage.search, query).desc(), *stable).limit(20)
    ).all()

    semantic = []
    if index_id is not None and vector is not None:
        distance = func.public.cosine_distance(
            PassageEmbedding.embedding, bindparam("query_vector", vector, type_=Vector(768)),
        )
        semantic = db.execute(
            base.join(PassageEmbedding, PassageEmbedding.passage_id == Passage.id)
            .where(PassageEmbedding.index_id == index_id, distance < 1)
            .order_by(distance, *stable).limit(20)
        ).all()
    references = {pid: (vid, did) for pid, vid, did in [*lexical, *semantic]}
    lex = {row[0]: n for n, row in enumerate(lexical, 1)}
    vec = {row[0]: n for n, row in enumerate(semantic, 1)}
    return Coverage(subquestion=question, hits=[
        Hit(passage_id=pid, version_id=references[pid][0], document_id=references[pid][1],
            score=score, lexical_rank=lex.get(pid), vector_rank=vec.get(pid))
        for pid, score in fuse(list(lex), list(vec))[:top_k]
    ])
