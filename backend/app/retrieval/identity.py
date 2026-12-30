"""Deterministic matching within an owned session. Never rewrite a source snapshot."""

import re
import unicodedata
from urllib.parse import unquote
from uuid import UUID

from app.retrieval.contracts import Paper


def provider_key(provider: str, paper_id: str) -> tuple[str, str]:
    key = paper_id.strip()
    if provider.casefold() == "semantic_scholar":
        key = re.sub(r"^(?:s2|paperid):\s*", "", key, flags=re.I).casefold()
    return provider.strip().casefold(), key


def normalize_doi(value: str | None) -> str | None:
    if not value:
        return None
    key = re.sub(r"^(?:doi:\s*|https?://(?:dx\.)?doi\.org/)", "", value.strip(), flags=re.I)
    key = unquote(key).strip().casefold()
    return key if re.fullmatch(r"10\.\d{4,9}/\S+", key) else None


def _title(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def match(
    paper: Paper, corpus: dict[UUID, list[Paper]],
) -> tuple[UUID | None, str | None]:
    identity = provider_key(paper.provider, paper.paper_id)
    doi = normalize_doi(paper.doi)
    by_doi = set()
    candidate = False
    for key, snapshots in corpus.items():
        for prior in snapshots:
            if identity == provider_key(prior.provider, prior.paper_id):
                return key, None
            if doi and normalize_doi(prior.doi) == doi:
                by_doi.add(key)
            if paper.year and paper.year == prior.year and _title(paper.title) == _title(prior.title):
                candidate = True
    if by_doi:
        if len(by_doi) == 1:
            key = next(iter(by_doi))
            if all(
                _title(p.title) == _title(paper.title)
                and (not p.year or not paper.year or p.year == paper.year)
                and normalize_doi(p.doi) in (None, doi)
                for p in corpus[key]
            ):
                return key, None
        return None, "ambiguous_doi"
    return None, "possible_title_year_match" if candidate else None
