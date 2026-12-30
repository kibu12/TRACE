# Phase 3B literature retrieval

The synchronous retrieval service accepts a validated Phase 3A `ResearchPlan` and returns
an `AgentResult[RetrievalResult]`. It checks the session owner, current state version,
cancellation and execution limits. Calling it leaves Phase 2 state and jobs unchanged.

## Local setup

Use the existing development database and Python 3.13 environment in `backend`.
Keep the existing `.env`. The retrieval defaults appear in `.env.example`. The
Semantic Scholar key is optional. Provide it privately through
`SEMANTIC_SCHOLAR_API_KEY` if available. The local factory requires `APP_ENV=development`.

```powershell
python -m pip install -r requirements.txt
python -m alembic upgrade head
python -m alembic check
python -m pytest -q -ra
```

Tests use synthetic source data, simulated HTTP and isolated PostgreSQL schemas.
Run live probes separately. They leave application tables untouched.

```powershell
python -m app.retrieval.smoke embeddings
python -m app.retrieval.smoke scholar
python -m app.retrieval.smoke metadata
```

The embedding probe checks two inputs on the local Ollama server. The search probe
requests one result and fetches its metadata by paper ID. The metadata probe uses
a fixed arXiv identifier. An exhausted HTTP 429 response produces
`scholar_rate_limited`. Respect the provider's cooldown before retrying.

## Calling the service

Pass the planner's validated output, the authenticated owner and the session's
current `state_version`. Only send queries intended for the external literature
provider. The service sends passage and subquestion text to the local embedding runtime.

```python
from app.core.database import SessionLocal
from app.retrieval.service import RetrievalService

service = RetrievalService.local(SessionLocal)
result = service.retrieve(
    plan,
    session_id=session_id,
    owner_subject=owner_subject,
    input_revision=state_version,
    retrieval_round=1,
)
```

- The service accepts up to five subquestions and ten searches. It honors stricter
  session limits and limits corpus membership to twenty papers. Searches share the
  round's budget. A session lock serializes corpus additions.
- The [Semantic Scholar Academic Graph API](https://api.semanticscholar.org/api-docs/)
  adapter spaces requests at least one second apart within a process. It makes at
  most three attempts per request. Long cooldowns return control to the caller.
- Exact provider IDs take precedence. Compatible normalized DOI matches retain
  original snapshots. Ambiguous DOI and title/year candidates stay separate.
- Abstracts have their own versions. Only explicit open-access PDF links qualify
  for download. Each hop requires HTTPS and a public destination. Defaults are
  20,000,000 bytes, 30 seconds and five redirects. The development store uses
  content hashes under `data/private-pdfs`. Keep this directory private. Other
  deployments can inject a `DocumentStore`.
- pypdf records raw and normalized pages, page numbers and available outline labels.
  There is no OCR. Empty or failed pages break passage continuity. Offsets index
  the saved normalized `extracted_text` in Unicode characters with an exclusive end.
  Two newlines separate pages. The parser and chunker versions belong to the
  referenced document version.
- Chunking estimates tokens using word fragments of up to eight characters and
  individual punctuation marks. It packs whole sentences up to 700 estimated
  tokens with up to 80 tokens of whole-sentence overlap. Short sources and tails
  can yield shorter passages. A single oversized sentence can span chunks.
- Ollama uses `embeddinggemma` via `/api/embed` at `http://localhost:11434`.
  Both paths collapse whitespace. Each index records provider, model, digest,
  768 dimensions and preprocessing version. A model change needs a new index.
  Embedding failures return an explicit warning and lexical results when available.
- For each subquestion, PostgreSQL selects up to twenty English full-text matches
  and twenty exact pgvector matches with positive cosine similarity within the
  session. Reciprocal rank fusion sums `1 / (60 + rank)` and returns up to five
  hits. Stable source, version and ordinal ordering resolves ties. Scores measure
  relevance only. Check coverage, warnings, access limitations, parsing failures
  and provider failures before using results.

## Reproducible evaluation

`tests/fixtures/retrieval_v1.json` uses three synthetic papers, three abstract
passages and one two-page full-text passage. `tests/test_retrieval.py` checks
the expected top paper using synthetic vectors, corpus isolation and provenance.
The test measures retrieval behavior only. Store any future pretrained and
fine-tuned quality measurements separately, with model, fixture and index versions.
The persisted retrieval run keeps the question, plan, source snapshots, passage
references, rankings and failures for later inspection.
