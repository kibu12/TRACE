"""Semantic Scholar Academic Graph, using relevance search and paper details."""

import math
import re
import time
from collections.abc import Callable, Iterator
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from threading import Lock
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from app.retrieval.config import RetrievalSettings
from app.retrieval.contracts import Paper, RetrievalError

_BASE = "https://api.semanticscholar.org/graph/v1/paper/"
# paperId is always included, even when fields are specified.
_FIELDS = "title,externalIds,abstract,authors,year,venue,url,isOpenAccess,openAccessPdf"
_TRANSIENT = {408, 429, 500, 502, 503, 504}
_ATTEMPTS = 3
_MAX_WAIT = 30
_MAX_PAPERS = 20


class _Pacer:
    """Serialize request starts and respect cooldowns across both endpoints."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.next_request = 0.0

    def wait(
        self, clock: Callable[[], float], sleep: Callable[[float], None], rate: float,
    ) -> None:
        delay = self.next_request - clock()
        if delay > _MAX_WAIT:
            # Never clamp a long Retry-After and send the request too soon.
            raise RetrievalError("scholar_rate_limited")
        if delay > 0:
            sleep(delay)
        self.next_request = clock() + 1 / rate


_PROCESS_PACER = _Pacer()


def _retry_after(value: str | None, now: datetime) -> float:
    if not value:
        return 0
    try:
        if value.isascii() and value.isdecimal():
            return float(value)
        deadline = parsedate_to_datetime(value)
        return max(0, (deadline - now).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return 0


def _payload(response: httpx.Response) -> dict:
    try:
        payload = response.json()
    except (ValueError, RecursionError):
        raise RetrievalError("scholar_invalid_response") from None
    if not isinstance(payload, dict):
        raise RetrievalError("scholar_invalid_response")
    return payload


def _valid_snapshot(value: object) -> bool:
    if isinstance(value, str):
        return re.search(r"[\x00\ud800-\udfff]", value) is None
    if isinstance(value, dict):
        return all(_valid_snapshot(k) and _valid_snapshot(v) for k, v in value.items())
    if isinstance(value, list):
        return all(_valid_snapshot(item) for item in value)
    return not isinstance(value, float) or math.isfinite(value)


def _paper(raw: object, retrieved_at: datetime) -> Paper:
    if not isinstance(raw, dict):
        raise RetrievalError("scholar_invalid_response")
    # Reject unrepresentable JSON before a provider snapshot can abort a
    # PostgreSQL transaction. Preserve every character of accepted snapshots.
    try:
        if not _valid_snapshot(raw):
            raise RetrievalError("scholar_invalid_response")
    except RecursionError:
        raise RetrievalError("scholar_invalid_response") from None
    ids = raw.get("externalIds")
    pdf = raw.get("openAccessPdf")
    authors = raw.get("authors")
    if authors is None:
        authors = []
    if not isinstance(authors, list) or not all(isinstance(a, dict) for a in authors):
        raise RetrievalError("scholar_invalid_response")
    pdf_url = pdf.get("url") if isinstance(pdf, dict) else None
    if raw.get("isOpenAccess") is not True or not isinstance(pdf_url, str) or not pdf_url.strip():
        pdf_url = None
    try:
        return Paper(
            provider="semantic_scholar",
            paper_id=raw.get("paperId"),
            title=raw.get("title"),
            doi=ids.get("DOI") if isinstance(ids, dict) else None,
            abstract=raw.get("abstract"),
            authors=[a["name"] for a in authors if a.get("name")],
            year=raw.get("year"),
            venue=raw.get("venue"),
            url=raw.get("url"),
            is_open_access=raw.get("isOpenAccess"),
            pdf_url=pdf_url,
            retrieved_at=retrieved_at,
            raw=raw,
        )
    except ValidationError:
        raise RetrievalError("scholar_invalid_response") from None


class SemanticScholar:
    def __init__(
        self, settings: RetrievalSettings, *, transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
        utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._settings = settings
        self._transport = transport
        self._clock = clock
        self._sleep = sleep
        self._utcnow = utcnow
        # A synthetic clock needs its own time origin. Live callers share one budget.
        self._pacer = _PROCESS_PACER if clock is time.monotonic else _Pacer()

    def _get(self, path: str, **params: str | int) -> dict:
        secret = self._settings.semantic_scholar_api_key
        key = secret.get_secret_value().strip() if secret else ""
        if not key.isascii() or (key and not key.isprintable()):
            raise RetrievalError("scholar_invalid_request")
        pacer = self._pacer
        with httpx.Client(
            transport=self._transport, timeout=self._settings.literature_request_timeout_seconds,
            headers={"x-api-key": key} if key else {}, follow_redirects=False,
        ) as client, pacer.lock:
            for attempt in range(_ATTEMPTS):
                pacer.wait(self._clock, self._sleep, self._settings.literature_max_requests_per_second)
                retry_after = 0.0
                try:
                    response = client.get(_BASE + path, params={"fields": _FIELDS, **params})
                except httpx.TimeoutException:
                    reason = "scholar_timeout"
                except httpx.TransportError:
                    reason = "scholar_unavailable"
                except (httpx.HTTPError, httpx.InvalidURL, UnicodeError):
                    raise RetrievalError("scholar_invalid_request") from None
                else:
                    status = response.status_code
                    if status == 200:
                        return _payload(response)
                    if status == 404:
                        raise RetrievalError("scholar_not_found")
                    if status not in _TRANSIENT:
                        raise RetrievalError("scholar_rejected")
                    reason = "scholar_rate_limited" if status == 429 else "scholar_unavailable"
                    retry_after = _retry_after(response.headers.get("Retry-After"), self._utcnow())
                backoff = max(2 ** attempt, retry_after)
                pacer.next_request = max(pacer.next_request, self._clock() + backoff)
            raise RetrievalError(reason)

    def paper(self, paper_id: str) -> Paper:
        if not paper_id.strip() or paper_id in {".", ".."}:
            raise RetrievalError("scholar_invalid_request")
        payload = self._get(quote(paper_id, safe=":"))
        return _paper(payload, self._utcnow())

    def search(
        self, query: str, *, limit: int,
        start_date: date | None = None, end_date: date | None = None,
    ) -> Iterator[Paper]:
        if not query.strip() or (start_date and end_date and start_date > end_date):
            raise RetrievalError("scholar_invalid_request")
        params = {"query": query}
        if start_date or end_date:
            params["publicationDateOrYear"] = f"{start_date or ''}:{end_date or ''}"
        remaining = min(limit, _MAX_PAPERS)
        offset = 0
        while remaining > 0:
            # Relevance search exposes only the first 1,000 matches.
            count = min(remaining, 1000 - offset)
            page = self._get("search", **params, offset=offset, limit=count)
            retrieved_at = self._utcnow()
            rows = page.get("data")
            if not isinstance(rows, list) or page.get("offset", offset) != offset:
                raise RetrievalError("scholar_invalid_response")
            for row in rows[:count]:
                yield _paper(row, retrieved_at)
                remaining -= 1
            next_offset = page.get("next")
            if not rows or remaining == 0 or next_offset is None:
                return
            if type(next_offset) is not int or next_offset <= offset:
                raise RetrievalError("scholar_invalid_response")
            if next_offset >= 1000:
                return
            offset = next_offset
