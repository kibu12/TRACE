from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

from app.retrieval.config import RetrievalSettings
from app.retrieval.contracts import RetrievalError
from app.retrieval.scholar import SemanticScholar

NOW = datetime(2026, 2, 5, tzinfo=timezone.utc)
PAPER = {"paperId": "aBc", "title": "Testing retrieval"}


class Graph:
    """Scripted HTTP responses with a virtual clock shared by requests and retries."""

    def __init__(self, *replies, key=None, rate=1):
        self.seconds = 0
        self.starts = []
        self.requests = []
        self.replies = iter(replies)
        self.source = SemanticScholar(
            RetrievalSettings(
                _env_file=None, semantic_scholar_api_key=key,
                literature_max_requests_per_second=rate, literature_request_timeout_seconds=7,
            ),
            transport=httpx.MockTransport(self.handle),
            clock=lambda: self.seconds, sleep=self.sleep,
            utcnow=lambda: NOW + timedelta(seconds=self.seconds),
        )

    def sleep(self, seconds):
        self.seconds += seconds

    def handle(self, request):
        self.starts.append(self.seconds)
        self.requests.append(request)
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)


def test_paper_preserves_provider_snapshot_and_requests_only_required_fields():
    raw = {
        **PAPER, "externalIds": {"DOI": "10.1234/Case", "ArXiv": "123"},
        "abstract": "Original.\nSecond line.", "authors": [{"authorId": "2", "name": "A García"}],
        "venue": "Journal", "year": 2020, "url": "https://example.org/publication",
        "isOpenAccess": True, "openAccessPdf": {"url": "https://example.org/article.pdf"},
    }
    graph = Graph(raw, key="test-only")
    paper = graph.source.paper("aBc")
    request, = graph.requests
    assert request.method == "GET"
    assert str(request.url).split("?")[0] == "https://api.semanticscholar.org/graph/v1/paper/aBc"
    assert request.headers["x-api-key"] == "test-only"
    assert "test-only" not in str(request.url)
    assert request.extensions["timeout"]["read"] == 7
    assert set(request.url.params["fields"].split(",")) == set(raw) - {"paperId"}
    assert paper.raw == raw and paper.retrieved_at == NOW
    assert (paper.provider, paper.paper_id, paper.doi) == ("semantic_scholar", "aBc", "10.1234/Case")
    assert paper.authors == ["A García"] and paper.abstract == raw["abstract"]
    assert (paper.title, paper.year, paper.venue, paper.url) == (raw["title"], 2020, "Journal", raw["url"])
    assert paper.is_open_access is True and paper.pdf_url == raw["openAccessPdf"]["url"]


@pytest.mark.parametrize("status, pdf", [
    (False, {"url": "https://example.org/restricted.pdf"}),
    (None, {"url": "https://example.org/unknown.pdf"}),
    (True, None), (True, {"url": " "}),
])
def test_no_pdf_without_explicit_open_access_and_url(status, pdf):
    raw = {**PAPER, "isOpenAccess": status, "openAccessPdf": pdf, "authors": None}
    paper = Graph(raw).source.paper("aBc")
    assert paper.pdf_url is None and paper.raw == raw
    assert paper.is_open_access is status
    assert paper.abstract is None and paper.doi is None and paper.authors == []


def test_invalid_nested_provider_text_cannot_reach_jsonb():
    graph = Graph({**PAPER, "authors": [{"name": "Bad\x00text"}]})
    with pytest.raises(RetrievalError, match="scholar_invalid_response"):
        graph.source.paper("aBc")


def test_lazy_pagination_preserves_filters_and_limits_across_endpoints():
    graph = Graph(
        {"offset": 0, "next": 3, "data": [PAPER]},
        {"offset": 3, "next": 4, "data": [{**PAPER, "paperId": "D"}, PAPER]},
        PAPER, key="", rate=0.5,
    )
    rows = graph.source.search("tree & graph", limit=2, start_date=date(2019, 2, 1), end_date=date(2020, 3, 2))
    assert next(rows).paper_id == "aBc" and len(graph.requests) == 1
    assert [row.paper_id for row in rows] == ["D"]
    graph.source.paper("aBc")
    assert graph.starts == [0, 2, 4]
    for request, offset, limit in zip(graph.requests[:2], ("0", "3"), ("2", "1")):
        assert request.url.path == "/graph/v1/paper/search"
        assert "x-api-key" not in request.headers
        params = request.url.params
        assert (params["offset"], params["limit"]) == (offset, limit)
        assert params["query"] == "tree & graph"
        assert params["publicationDateOrYear"] == "2019-02-01:2020-03-02"


def test_application_cap_and_open_ended_date_range():
    graph = Graph({"data": [PAPER] * 21, "next": 21})
    assert list(graph.source.search("x", limit=0)) == []
    assert len(list(graph.source.search("x", limit=100, end_date=date(2020, 1, 2)))) == 20
    request, = graph.requests
    assert request.url.params["limit"] == "20"
    assert request.url.params["publicationDateOrYear"] == ":2020-01-02"


def test_throttling_honors_both_retry_after_formats_across_retries_and_search():
    graph = Graph(
        httpx.Response(429, headers={"Retry-After": "4"}),
        httpx.Response(503, headers={"Retry-After": format_datetime(NOW + timedelta(seconds=10))}),
        PAPER, {"data": []},
    )
    assert graph.source.paper("aBc").retrieved_at == NOW + timedelta(seconds=10)
    assert list(graph.source.search("x", limit=1)) == []
    assert graph.starts == [0, 4, 10, 11]


def test_long_retry_after_fails_fast_without_retrying_early_on_next_call():
    graph = Graph(httpx.Response(429, headers={"Retry-After": "3600"}), PAPER)
    for _ in range(2):
        with pytest.raises(RetrievalError, match="scholar_rate_limited"):
            graph.source.paper("aBc")
    assert graph.starts == [0] and graph.seconds == 0
    graph.seconds = 3600
    assert graph.source.paper("aBc").paper_id == "aBc"


@pytest.mark.parametrize("reply, code", [
    (httpx.ReadTimeout("private details"), "scholar_timeout"),
    (httpx.ConnectError("private details"), "scholar_unavailable"),
    (httpx.Response(502), "scholar_unavailable"),
    (httpx.Response(429, headers={"Retry-After": "invalid"}), "scholar_rate_limited"),
])
def test_bounded_failures_are_redacted(reply, code):
    graph = Graph(reply, reply, reply, key="test-only")
    with pytest.raises(RetrievalError) as exc:
        graph.source.paper("aBc")
    assert str(exc.value) == exc.value.code == code
    assert graph.starts == [0, 1, 3]


@pytest.mark.parametrize("reply, code", [
    (httpx.Response(404), "scholar_not_found"),
    (httpx.Response(403, text="private"), "scholar_rejected"),
    (httpx.Response(302, headers={"Location": "https://example.org"}), "scholar_rejected"),
    (httpx.Response(200, text="malformed"), "scholar_invalid_response"),
    ({"data": [dict(title="Missing ID")]}, "scholar_invalid_response"),
    ({"data": [PAPER], "next": 0}, "scholar_invalid_response"),
    ({"data": "invalid"}, "scholar_invalid_response"),
])
def test_invalid_responses_and_permanent_errors_are_not_retried(reply, code):
    graph = Graph(reply)
    with pytest.raises(RetrievalError) as exc:
        list(graph.source.search("x", limit=2))
    assert exc.value.code == code
    assert graph.starts == [0]
