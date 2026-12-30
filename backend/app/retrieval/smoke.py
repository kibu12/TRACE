"""Explicit, read-only live probes. No session, database writes or PDF downloads."""

import argparse
import json
from time import perf_counter

from app.retrieval.config import RetrievalSettings
from app.retrieval.contracts import Paper, RetrievalError
from app.retrieval.embeddings import OllamaEmbedder
from app.retrieval.scholar import SemanticScholar


def _summary(paper: Paper) -> dict:
    return {
        "paper_id": paper.paper_id, "title": paper.title, "doi": paper.doi,
        "year": paper.year, "author_count": len(paper.authors), "has_abstract": bool(paper.abstract),
        "open_access": paper.is_open_access, "has_pdf_url": bool(paper.pdf_url),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("probe", choices=["embeddings", "scholar", "metadata"])
    args = parser.parse_args()
    start = perf_counter()
    try:
        settings = RetrievalSettings()
        if args.probe == "embeddings":
            model = OllamaEmbedder(settings)
            vectors = model.embed([
                "Urban trees shade city streets.",
                "How does canopy cover affect street temperature?",
            ])
            print(json.dumps({**model.spec.model_dump(), "lengths": list(map(len, vectors))}))
        else:
            source = SemanticScholar(settings)
            if args.probe == "metadata":
                paper = source.paper("ARXIV:1706.03762")
            else:
                first = next(source.search("urban tree canopy street temperature", limit=1), None)
                if first is None:
                    raise RetrievalError("no_search_results")
                print("Search", json.dumps(_summary(first)), flush=True)
                paper = source.paper(first.paper_id)
                if first.paper_id != paper.paper_id:
                    raise RetrievalError("paper_id_mismatch")
            print("Metadata", json.dumps(_summary(paper)))
    except RetrievalError as exc:
        print("FAIL", exc.code)
        return 1
    print(f"PASS {args.probe} {perf_counter() - start:.3f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
