"""Synthetic fixtures only. PostgreSQL tables live in per-test Alembic schemas."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.agents.base import AgentResult
from app.agents.planner import ResearchPlan
from app.models import (
    AuditEvent, DocumentVersion, EmbeddingIndex, IdempotencyRecord, Passage, PassageEmbedding,
    ResearchJob, ResearchSession, RetrievalRun, SessionDocument, StageRun,
)
from app.retrieval.config import RetrievalSettings
from app.retrieval.contracts import EmbeddingSpec, Extraction, Page, Paper, RetrievalError
from app.retrieval.documents import LocalDocumentStore
from app.retrieval.identity import match, normalize_doi, provider_key
from app.retrieval.passages import chunk
from app.retrieval.ranking import fuse
from app.retrieval.results import RetrievalResult
from app.retrieval.scholar import SemanticScholar
from app.retrieval.service import RetrievalService, validate_references
from app.services.jobs import enqueue
from app.worker import run
from app.worker.queue import INFRASTRUCTURE

FIXTURE = json.loads((Path(__file__).parent / "fixtures/retrieval_v1.json").read_text())
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def plan(**changes):
    return ResearchPlan(**{
        "objective": "Compare street measurements.",
        "subquestions": [FIXTURE["subquestion"]], "search_queries": FIXTURE["queries"],
        "filters": {"start_date": "2018-01-01", "end_date": None},
        "evidence_requirements": ["Field measurements"], "stopping_rules": ["Coverage reached"],
        **changes,
    })


class Vectors:
    # Deliberately synthetic: a small deterministic retrieval oracle, no model evaluation.
    spec = EmbeddingSpec(
        provider="fixture", model="fixture-encoder", digest="test", dimensions=768,
        index_version="fixture-1", preprocessing_version="test-1",
    )

    def embed(self, texts):
        def vector(text):
            if "laboratory" in text:
                return [-1.0, 0.0]
            if "shade" in text or "morning" in text:
                return [0.5, 0.5]
            return [1.0, 0.0]
        return [vector(text) + [0.0] * 766 for text in texts]


class PDF:
    def __init__(self):
        self.downloads = []

    def download(self, url):
        self.downloads.append(url)
        return b"%PDF-fixture"

    def extract(self, data):
        return Extraction(parser_version="fixture-parser-v1", pages=[
            Page(number=n, raw=text, normalized=text, section="Methods")
            for n, text in enumerate(FIXTURE["pages"], 1)
        ])


class Papers:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def search(self, query, **kwargs):
        self.calls.append((query, kwargs))
        yield from self.rows


def paper(i, **changes):
    return Paper(**{
        "provider": "semantic_scholar", "paper_id": f"test-{i}", "title": f"Street {i}",
        "abstract": "Canopy and temperature.", "year": 2020, "retrieved_at": NOW,
        "raw": {"fixture": i}, **changes,
    })


def new_session(factory, **limits):
    with factory.begin() as db:
        row = ResearchSession(owner_subject="test", question=FIXTURE["question"], limits_json=limits)
        db.add(row)
        db.flush()
        return dict(session_id=row.id, owner_subject="test", input_revision=1)


def service(factory, tmp_path, papers):
    return RetrievalService(
        factory, Papers(papers), Vectors(), PDF(), LocalDocumentStore(tmp_path / "private"),
    )


def test_upgrade_preserves_all_five_populated_phase_two_tables(factory, created, queue):
    # The factory is scoped to its own temporary schema. No public tables are touched.
    with factory.begin() as db:
        session = db.get(ResearchSession, UUID(created.split("/")[-1]), with_for_update=True)
        enqueue(db, session, INFRASTRUCTURE, 1)
    assert run.run_once(queue)
    with factory.begin() as db:
        config = Config("alembic.ini")
        conn = db.connection()
        assert conn.scalar(select(func.current_schema())).startswith("trace_test_")
        config.attributes["connection"] = conn
        command.downgrade(config, "0003_worker_history")

        def snapshot():
            return {
                model.__tablename__: conn.execute(select(model.__table__).order_by(model.id)).all()
                for model in (ResearchSession, ResearchJob, StageRun, AuditEvent, IdempotencyRecord)
            }

        before = snapshot()
        assert all(before.values())
        command.upgrade(config, "0004_evidence")
        assert snapshot() == before


def test_hybrid_fixture_and_persistent_provenance(factory, tmp_path):
    context = new_session(factory)
    calls = []

    def handler(request):
        calls.append(request)
        assert request.url.params["publicationDateOrYear"] == "2018-01-01:"
        rows = FIXTURE["papers"]
        return httpx.Response(200, json={"data": rows[:2] if len(calls) == 1 else rows[1:]})

    target = service(factory, tmp_path, [])
    target.source = SemanticScholar(
        RetrievalSettings(_env_file=None), transport=httpx.MockTransport(handler),
        clock=lambda: 0.0, sleep=lambda _: None,
    )
    result = target.retrieve(plan(), **context)
    assert [r.url.params["query"] for r in calls] == FIXTURE["queries"]
    assert result.status == "ok"
    assert target.pdf.downloads == ["https://papers.invalid/fixture-a.pdf"]
    out = result.output
    assert len(out.sources) == 3 and len(out.access_limitations) == 2
    assert out.embedding == Vectors.spec
    assert sum(len(v.passage_ids) for s in out.sources for v in s.versions) == FIXTURE["expected_passages"]
    hits = out.coverage[0].hits
    assert hits[0].lexical_rank == hits[0].vector_rank == 1
    assert hits[0].score == pytest.approx(2 / 61)
    assert any(h.lexical_rank is None for h in hits)
    assert any(h.vector_rank is None for h in hits)
    first = next(s for s in out.sources if s.document_id == hits[0].document_id)
    assert first.snapshots[0].paper_id == FIXTURE["expected_first"]
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(PassageEmbedding)) == 4
        assert db.scalar(select(func.public.vector_dims(PassageEmbedding.embedding))) == 768
        for passage in db.scalars(select(Passage)):
            version = db.get(DocumentVersion, passage.version_id)
            assert version.extracted_text[passage.start_offset:passage.end_offset] == passage.text
            if version.kind == "full_text":
                assert passage.page_start == 1 and passage.page_end == 2
                assert passage.sections == ["Methods"] and version.storage_key == version.fingerprint
                assert version.pages[0]["raw"] == FIXTURE["pages"][0]
            else:
                assert passage.page_start is None and passage.sections == ["Abstract"]
        run = db.get(RetrievalRun, result.run_id)
        assert run.question == FIXTURE["question"] and run.plan == plan().model_dump(mode="json")
        assert AgentResult[RetrievalResult].model_validate_json(json.dumps(run.result)) == result
        session = db.get(ResearchSession, result.session_id)
        assert session.state == "CREATED" and session.state_version == 1


def test_session_isolation_even_with_same_paper(factory, tmp_path):
    first, second = new_session(factory), new_session(factory)
    target = service(factory, tmp_path, [paper(1)])
    a = target.retrieve(plan(), **first).output
    target.source = Papers([paper(1, abstract="Canopy temperature in a different release.")])
    b = target.retrieve(plan(), **second).output
    assert a.sources[0].document_id == b.sources[0].document_id
    assert a.coverage[0].hits[0].passage_id != b.coverage[0].hits[0].passage_id
    with pytest.raises(RetrievalError, match="foreign_passage"):
        validate_references(a.sources, b.coverage)
    with pytest.raises(RetrievalError, match="session_not_found"):
        target.retrieve(plan(), **{**second, "owner_subject": "stranger"})
    with pytest.raises(RetrievalError, match="stale_revision"):
        target.retrieve(plan(), **{**second, "input_revision": 2})


def test_unchanged_content_is_reused_and_updates_append_versions(factory, tmp_path):
    context = new_session(factory)
    target = service(factory, tmp_path, [paper(1)])
    target.retrieve(plan(), **context)
    again = target.retrieve(plan(), retrieval_round=2, **context).output
    assert len(again.sources[0].versions) == 1
    target.source = Papers([paper(1, abstract="Revised canopy temperature data.")])
    updated = target.retrieve(plan(), retrieval_round=3, **context).output
    assert len(updated.sources[0].versions) == len(updated.sources[0].snapshots) == 2
    with pytest.raises(IntegrityError), factory.begin() as db:
        db.execute(update(Passage).values(text="changed"))


def test_index_isolation_and_same_version_collision(factory, tmp_path):
    ctx = new_session(factory)
    target = service(factory, tmp_path, [paper(1)])
    target.retrieve(plan(), **ctx)
    target.embedder.spec = Vectors.spec.model_copy(update={"digest": "different"})
    with pytest.raises(RetrievalError, match="incompatible_embedding_index"):
        target.retrieve(plan(), **ctx)
    target.embedder.spec = target.embedder.spec.model_copy(update={"index_version": "fixture-2"})
    target.retrieve(plan(), **ctx)
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(EmbeddingIndex)) == 2
        assert db.scalar(select(func.count()).select_from(PassageEmbedding)) == 2
    with pytest.raises(ValidationError):
        EmbeddingSpec(**{**Vectors.spec.model_dump(), "dimensions": 384})


def test_limits_and_cumulative_session_cap(factory, tmp_path):
    target = service(factory, tmp_path, [paper(i) for i in range(25)])
    ctx = new_session(factory, max_processed_papers=50)
    out = target.retrieve(plan(search_queries=["temperature"]), **ctx).output
    assert len(out.sources) == 20
    assert target.source.calls[0][1]["limit"] == 20
    target.source = Papers([paper(999)])
    out = target.retrieve(plan(), **ctx).output
    assert len(out.sources) == 20 and "session_paper_limit" in out.warnings
    with pytest.raises(RetrievalError, match="retrieval_limit_exceeded"):
        target.retrieve(plan(), **new_session(factory, max_search_queries=1))
    with pytest.raises(RetrievalError, match="retrieval_limit_exceeded"):
        target.retrieve(plan(), retrieval_round=4, **ctx)
    with pytest.raises(ValidationError):
        plan(search_queries=[f"term {i}" for i in range(11)])
    with pytest.raises(ValidationError):
        plan(subquestions=[f"Question {i}?" for i in range(6)])


def test_concurrent_cap(factory, tmp_path):
    context = new_session(factory, max_processed_papers=1)

    def run(n):
        return service(factory, tmp_path, [paper(n)]).retrieve(plan(), **context)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(run, (1, 2)))
    assert all(len(r.output.sources) == 1 for r in results)
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(SessionDocument)) == 1


def test_degraded_service_retains_abstract_and_reports_failures(factory, tmp_path):
    target = service(factory, tmp_path, [paper(1, is_open_access=True, pdf_url="https://papers.invalid")])

    def malformed(_):
        raise RetrievalError("pdf_invalid")

    target.pdf.extract = malformed
    target.embedder.embed = lambda _: [[0.5]]
    result = target.retrieve(plan(), **new_session(factory))
    assert result.status == "partial"
    assert result.output.failures[0].code == "embedding_dimension_mismatch"
    assert result.output.parsing_failures[0].code == "pdf_invalid"
    assert result.output.coverage[0].hits[0].vector_rank is None
    assert len(result.output.sources[0].versions) == 2
    assert sum(len(v.passage_ids) for v in result.output.sources[0].versions) == 1


def test_no_unauthorized_downloads_or_fabricated_hits(factory, tmp_path):
    target = service(factory, tmp_path, [paper(1, abstract=None, is_open_access=False, pdf_url="https://x")])
    result = target.retrieve(plan(), **new_session(factory))
    assert result.status == "partial" and not result.output.coverage[0].hits
    assert not target.pdf.downloads and not result.output.sources[0].versions


def test_rate_limited_search_is_a_recorded_partial_round(factory, tmp_path):
    target = service(factory, tmp_path, [])
    calls = []

    def throttled(query, **kwargs):
        calls.append(query)
        raise RetrievalError("scholar_rate_limited")

    target.source.search = throttled
    result = target.retrieve(plan(), **new_session(factory))
    assert calls == [FIXTURE["queries"][0]]
    assert result.status == "partial" and result.output.sources == []
    assert not result.output.coverage[0].hits
    assert result.output.failures[0].code == "scholar_rate_limited"
    assert result.output.failures[0].query == calls[0]
    with factory() as db:
        assert db.get(RetrievalRun, result.run_id).result == result.model_dump(mode="json")


def test_doi_aliases_preserve_both_original_snapshots(factory, tmp_path):
    first = paper(1, doi="10.1234/a")
    alias = paper(2, title=first.title, doi="https://doi.org/10.1234/A")
    similar = paper(3, title=first.title)
    target = service(factory, tmp_path, [first, alias, similar])
    result = target.retrieve(plan(), **new_session(factory))
    assert "possible_title_year_match" in result.warnings
    primary, candidate = result.output.sources
    assert primary.snapshots == [first, alias] and candidate.snapshots == [similar]
    assert len(primary.versions) == 1
    assert primary.document_id != candidate.document_id


def test_identifier_priority_and_ambiguous_candidates():
    assert provider_key("semantic_scholar", " S2:ABC ") == ("semantic_scholar", "abc")
    assert normalize_doi(" https://doi.org/10.1234%2FAbC ") == "10.1234/abc"
    assert normalize_doi("not a DOI") is None
    a = paper(1, doi="10.1234/abc")
    key = uuid4()
    corpus = {key: [a]}
    assert match(paper(1, title="Renamed"), corpus) == (key, None)
    assert match(paper(2, doi="doi:10.1234/ABC", title=a.title), corpus) == (key, None)
    assert match(paper(2, doi=a.doi), corpus) == (None, "ambiguous_doi")
    assert match(paper(2, title=a.title), corpus) == (None, "possible_title_year_match")


def test_deterministic_sentences_offsets_and_overlap():
    sentence = " ".join(["word"] * 19) + "."
    text = " ".join([sentence] * 80)
    page = Page(number=1, raw=text, normalized=text)
    saved, spans = chunk([page])
    assert (saved, spans) == chunk([page]) and len(spans) == 3
    assert all(saved[s.start:s.end].endswith(".") for s in spans)
    assert spans[0].start == 0 and spans[-1].end == len(text)
    for a, b in zip(spans, spans[1:]):
        assert saved[b.start:a.end] == " ".join([sentence] * 4)


@pytest.mark.parametrize("length", [690, 800])
def test_long_sentence_never_yields_a_duplicate_overlap(length):
    prefix = "Short sentence. " * 230
    text = prefix + "word " * length + "end."
    saved, spans = chunk([Page(number=1, raw=text, normalized=text)])
    assert len(spans) == (2 if length == 690 else 3)
    assert spans[1].start == len(prefix) and spans[-1].end == len(saved)
    assert all(b.end > a.end for a, b in zip(spans, spans[1:]))


def test_empty_page_separates_text_and_offsets_are_unicode_characters():
    pages = [Page(number=n, raw=s, normalized=s) for n, s in enumerate(["αβ 🌳.", "", "Café."], 1)]
    text, spans = chunk(pages)
    assert [(s.page_start, text[s.start:s.end]) for s in spans] == [(1, "αβ 🌳."), (3, "Café.")]


def test_fusion_tie_break_is_stable():
    a, b = UUID(int=1), UUID(int=2)
    assert [pid for pid, score in fuse([a, b], [b, a])] == [a, b]
