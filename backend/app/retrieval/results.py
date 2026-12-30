from typing import Literal
from uuid import UUID

from pydantic import Field, PositiveInt

from app.retrieval.contracts import EmbeddingSpec, Paper, Record, Text


class VersionRef(Record):
    version_id: UUID
    kind: Literal["abstract", "full_text"]
    parser_version: Text
    fingerprint: Text
    passage_ids: list[UUID]


class Source(Record):
    document_id: UUID
    snapshots: list[Paper] = Field(min_length=1)
    versions: list[VersionRef]


class Hit(Record):
    passage_id: UUID
    document_id: UUID
    version_id: UUID
    score: float = Field(gt=0)
    lexical_rank: PositiveInt | None
    vector_rank: PositiveInt | None


class Coverage(Record):
    subquestion: Text
    hits: list[Hit]


class Issue(Record):
    code: Text
    paper_id: str | None = None
    query: str | None = None


class RetrievalResult(Record):
    retrieval_round: PositiveInt
    sources: list[Source] = Field(max_length=20)
    coverage: list[Coverage] = Field(max_length=5)
    embedding: EmbeddingSpec | None
    ranking_version: Literal["rrf-60-v1"] = "rrf-60-v1"
    access_limitations: list[Issue] = Field(default_factory=list)
    parsing_failures: list[Issue] = Field(default_factory=list)
    failures: list[Issue] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
