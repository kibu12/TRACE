"""Offsets are end-exclusive Python character indices in DocumentVersion.extracted_text."""

import re
from bisect import bisect_right
from dataclasses import dataclass

from app.retrieval.contracts import Page

CHUNK_VERSION = "sentence-v1"
# Estimate tokens without downloading a tokenizer. Long sentences are split only
# when no sentence boundary fits the hard limit.
_TOKEN = re.compile(r"\w{1,8}|[^\w\s]")
_END = re.compile(r"""[.!?。？！]["'”’)]*(?:\s|$)""")
_ABBREV = re.compile(r"\b(?:Dr|Prof|Fig|Mr|Ms|al|i\.e|e\.g)\.$", re.I)


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    page_start: int | None
    page_end: int | None
    sections: list[str]


def _windows(text: str):
    tokens = list(_TOKEN.finditer(text))
    if not tokens:
        return
    ends = [token.end() for token in tokens]
    boundaries = []
    for match in _END.finditer(text):
        if not _ABBREV.search(text[max(0, match.start() - 8):match.start() + 1]):
            boundaries.append(bisect_right(ends, match.end()))
    start = previous_stop = 0
    while start < len(tokens):
        stop = min(start + 700, len(tokens))
        if stop < len(tokens):
            pos = bisect_right(boundaries, stop)
            if pos and boundaries[pos - 1] > previous_stop:
                stop = boundaries[pos - 1]
            elif start < previous_stop:
                # The next sentence may fit in full once we drop the overlap.
                start = previous_stop
                continue
        yield tokens[start].start(), ends[stop - 1]
        if stop == len(tokens):
            break
        # Overlap only whole sentences. Never let the overlap stall the cursor.
        pos = bisect_right(boundaries, max(start, stop - 81))
        previous_stop = stop
        start = min(stop, boundaries[pos]) if pos < len(boundaries) else stop


def chunk(pages: list[Page], *, abstract: bool = False) -> tuple[str, list[Span]]:
    text = "\n\n".join(page.normalized for page in pages)
    ranges = []
    offset = 0
    for page in pages:
        end = offset + len(page.normalized)
        ranges.append((offset, end, page))
        offset = end + 2
    spans = []
    # Empty pages represent extraction gaps. Do not concatenate evidence across them.
    start = 0
    for i in range(len(pages) + 1):
        if i < len(pages) and pages[i].normalized.strip():
            continue
        if start < i:
            base = ranges[start][0]
            for lo, hi in _windows(text[base:ranges[i - 1][1]]):
                lo, hi = lo + base, hi + base
                covered = [p for a, b, p in ranges[start:i] if a < hi and b > lo]
                sections = list(dict.fromkeys(p.section for p in covered if p.section))
                spans.append(Span(
                    lo, hi, None if abstract else covered[0].number,
                    None if abstract else covered[-1].number, sections,
                ))
        start = i + 1
    return text, spans
