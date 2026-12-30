"""Synchronous retrieval. Application callers supply an authenticated subject and revision."""

import hashlib
from datetime import UTC, datetime
from itertools import batched, islice
from math import ceil
from uuid import UUID, uuid4

from sqlalchemy import exists
from sqlalchemy.orm import Session, sessionmaker

from app.agents.base import AgentResult
from app.agents.planner import ResearchPlan
from app.core.config import ExecutionLimits, get_settings
from app.models import Passage, PassageEmbedding, RetrievalRun
from app.retrieval import corpus
from app.retrieval.config import RetrievalSettings
from app.retrieval.contracts import (
    DocumentStore, Embedder, EmbeddingSpec, Extraction, LiteratureSource, Page, Paper,
    PDFProcessor, RetrievalError,
)
from app.retrieval.documents import LocalDocumentStore, SecurePDF
from app.retrieval.embeddings import OllamaEmbedder, validate_vectors
from app.retrieval.identity import provider_key
from app.retrieval.ranking import rank
from app.retrieval.results import Coverage, Issue, RetrievalResult, Source
from app.retrieval.scholar import SemanticScholar


def validate_references(sources: list[Source], coverage: list[Coverage]) -> None:
    members = {
        (source.document_id, version.version_id, pid)
        for source in sources for version in source.versions for pid in version.passage_ids
    }
    for row in coverage:
        for hit in row.hits:
            if (hit.document_id, hit.version_id, hit.passage_id) not in members:
                raise RetrievalError("foreign_passage")


class RetrievalService:
    def __init__(
        self, factory: sessionmaker[Session], source: LiteratureSource, embedder: Embedder,
        pdf: PDFProcessor, storage: DocumentStore,
    ):
        self.factory = factory
        self.source = source
        self.embedder = embedder
        self.pdf = pdf
        self.storage = storage

    @classmethod
    def local(cls, factory: sessionmaker[Session]) -> "RetrievalService":
        if get_settings().app_env != "development":
            raise RetrievalError("local_storage_development_only")
        cfg = RetrievalSettings()
        return cls(
            factory, SemanticScholar(cfg), OllamaEmbedder(cfg),
            SecurePDF(cfg), LocalDocumentStore(cfg.document_storage_root),
        )

    def _acquire(
        self, ctx: corpus.Context, membership: UUID, paper: Paper,
        access: list[Issue], parsing: list[Issue],
    ) -> None:
        if paper.abstract and paper.abstract.strip():
            page = Page(
                number=1, raw=paper.abstract, normalized=" ".join(paper.abstract.split()),
                section="Abstract",
            )
            abstract = corpus.Content(
                kind="abstract", fingerprint=hashlib.sha256(paper.abstract.encode()).hexdigest(),
                retrieved_at=paper.retrieved_at,
                extraction=Extraction(parser_version="abstract-whitespace-v1", pages=[page]),
            )
            with self.factory.begin() as db:
                corpus.save_version(db, ctx, membership, paper, abstract)
        else:
            access.append(Issue(code="abstract_unavailable", paper_id=paper.paper_id))

        if paper.is_open_access is not True or not paper.pdf_url:
            access.append(Issue(code="no_open_pdf", paper_id=paper.paper_id))
            return
        try:
            data = self.pdf.download(paper.pdf_url)
            timestamp = datetime.now(UTC)
            key = self.storage.save(data)
        except RetrievalError as exc:
            access.append(Issue(code=exc.code, paper_id=paper.paper_id))
            return
        try:
            extraction = self.pdf.extract(data)
        except RetrievalError as exc:
            extraction = Extraction(
                parser_version=getattr(self.pdf, "parser_version", type(self.pdf).__name__),
                pages=[], failures=[exc.code],
            )
        parsing.extend(Issue(code=code, paper_id=paper.paper_id) for code in extraction.failures)
        pdf = corpus.Content(
            kind="full_text", fingerprint=hashlib.sha256(data).hexdigest(), storage_key=key,
            retrieved_at=timestamp, extraction=extraction,
        )
        with self.factory.begin() as db:
            corpus.save_version(db, ctx, membership, paper, pdf)

    def _collect(
        self, ctx: corpus.Context, plan: ResearchPlan, cap: int, access: list[Issue],
        parsing: list[Issue], failures: list[Issue], warnings: list[str],
    ) -> None:
        seen = set()
        for i, query in enumerate(plan.search_queries):
            if len(seen) >= cap:
                break
            # Share the remaining quota across the remaining queries.
            limit = ceil((cap - len(seen)) / (len(plan.search_queries) - i))
            try:
                papers = self.source.search(
                    query, limit=limit, start_date=plan.filters.start_date,
                    end_date=plan.filters.end_date,
                )
                for paper in islice(papers, limit):
                    identity = provider_key(paper.provider, paper.paper_id)
                    if identity in seen:
                        continue
                    seen.add(identity)
                    with self.factory.begin() as db:
                        membership, warning = corpus.register(db, ctx, paper, cap)
                    if warning and warning not in warnings:
                        warnings.append(warning)
                    if membership:
                        self._acquire(ctx, membership, paper, access, parsing)
            except RetrievalError as exc:
                if exc.code in ("session_closed", "session_not_found", "stale_revision", "foreign_source"):
                    raise
                failures.append(Issue(code=exc.code, query=query))
                if exc.code in ("scholar_rate_limited", "scholar_rejected"):
                    break

    def _vectors(self, spec: EmbeddingSpec, texts: list[str]) -> list[list[float]]:
        vectors = validate_vectors(self.embedder.embed(texts), len(texts))
        if self.embedder.spec != spec:
            raise RetrievalError("embedding_model_changed")
        return vectors

    def _index(self, ctx: corpus.Context, spec: EmbeddingSpec) -> UUID:
        with self.factory.begin() as db:
            ctx.check(db, lock=True)
            index_id = corpus.index_for(db, spec)
            missing = db.execute(
                corpus.passages(ctx.session_id).where(~exists().where(
                    PassageEmbedding.passage_id == Passage.id,
                    PassageEmbedding.index_id == index_id,
                )).order_by(Passage.version_id, Passage.ordinal)
            ).all()
        for batch in batched(missing, 16):
            vectors = self._vectors(spec, [row.text for row in batch])
            with self.factory.begin() as db:
                corpus.store_vectors(db, ctx, spec, [row.id for row in batch], vectors)
        return index_id

    def retrieve(
        self, plan: ResearchPlan, *, session_id: UUID, owner_subject: str,
        input_revision: int, retrieval_round: int = 1,
    ) -> AgentResult[RetrievalResult]:
        """Run one bounded round without advancing or modifying the Phase 2 session."""
        # Revalidate mutable nested lists even if the caller retained a frozen model.
        plan = ResearchPlan.model_validate(plan.model_dump())
        ctx = corpus.Context(session_id, owner_subject, input_revision)
        with self.factory() as db:
            session = ctx.check(db)
            limits = ExecutionLimits.model_validate(session.limits_json)
            question = session.question
        if (
            len(plan.subquestions) > limits.max_subquestions
            or len(plan.search_queries) > limits.max_search_queries
            or type(retrieval_round) is not int
            or not 1 <= retrieval_round <= limits.max_retrieval_retry_rounds + 1
        ):
            raise RetrievalError("retrieval_limit_exceeded")

        access: list[Issue] = []
        parsing: list[Issue] = []
        failures: list[Issue] = []
        warnings: list[str] = []
        self._collect(
            ctx, plan, min(20, limits.max_processed_papers), access, parsing, failures, warnings,
        )
        spec = index_id = None
        vectors: list[list[float] | None] = [None] * len(plan.subquestions)
        with self.factory() as db:
            has_passages = db.execute(corpus.passages(session_id).limit(1)).first() is not None
        if has_passages:
            try:
                spec = self.embedder.spec
                index_id = self._index(ctx, spec)
                vectors = self._vectors(spec, plan.subquestions)
            except RetrievalError as exc:
                if not exc.code.startswith("embedding_"):
                    raise
                failures.append(Issue(code=exc.code))
                warnings.append("Vector retrieval unavailable. Rankings use full-text search only.")
                index_id = None
        else:
            warnings.append("No usable passages were acquired.")
        if parsing:
            warnings.append("Some PDF text or section metadata could not be extracted.")
        if failures:
            warnings.append("Retrieval was incomplete. See failures for details.")
        with self.factory.begin() as db:
            ctx.check(db, lock=True)
            sources = corpus.catalog(db, session_id)
            coverage = [
                rank(db, session_id, q, index_id, v)
                for q, v in zip(plan.subquestions, vectors, strict=True)
            ]
            validate_references(sources, coverage)
            if any(not item.hits for item in coverage):
                warnings.append("One or more subquestions have no matching passages.")
            output = RetrievalResult(
                retrieval_round=retrieval_round, sources=sources, coverage=coverage,
                embedding=spec, access_limitations=access, parsing_failures=parsing,
                failures=failures, warnings=warnings,
            )
            result = AgentResult[RetrievalResult](
                schema_version="1.0", run_id=uuid4(), session_id=session_id,
                input_revision=input_revision, agent_name="literature_retrieval",
                agent_version="1.0", model_id=spec.model if spec else "unavailable",
                prompt_version="no-prompt", status="partial" if warnings else "ok",
                output=output, warnings=warnings,
            )
            db.add(RetrievalRun(
                id=result.run_id, session_id=session_id, input_revision=input_revision,
                question=question, plan=plan.model_dump(mode="json"), result=result.model_dump(mode="json"),
            ))
        return result
