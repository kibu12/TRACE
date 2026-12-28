# TRACE — Initial Architecture

TRACE uses a hybrid-autonomous workflow: agents conduct bounded research, and a human approves a versioned evidence package before report generation.

## Logical components

```text
Browser -> React + TypeScript -> FastAPI -> PostgreSQL
                                      ^
                                      |
                         Database-backed worker
                                      |
                Planner / Retriever / Verifier / Writer
                    |         |          |         |
                 Sources   LLM adapter  Evidence  Reports
```

Phase 2 implements the [database-backed worker and orchestration API](phase-2-orchestration.md). Research handlers and agent integrations are planned.

## Technology decisions

| Concern | Initial choice |
|---|---|
| Frontend | React + TypeScript + Vite |
| API | Python + FastAPI |
| Persistence | PostgreSQL |
| Vector search | pgvector |
| Background execution | Separate Python worker polling PostgreSQL |

## Trust boundaries

- API owns identity, authorisation, validation and revision checks.
- Orchestrator owns stage transitions, budgets and approval gates.
- Agents return structured outputs; they cannot approve evidence or publish reports.
- Human decisions remain separate from machine verification labels.
- Retrieved documents are untrusted data, never instructions.
- Send only selected passages and required metadata to model providers.
- Report writer consumes a frozen, approved evidence package.

## Phase 1 status

Implemented: initial React shell, FastAPI health routes, local PostgreSQL/pgvector Compose service, environment templates and backend health tests.

Phase 2 adds application tables, worker lifecycle and a development-only identity. Production authentication, agent operations, source adapters and report workflow remain open.

## Database integration (Phase 1)

- SQLAlchemy engine uses the configured `DATABASE_URL` and enables connection pre-ping.
- The health readiness route checks both PostgreSQL connectivity and the `vector` extension.
- Alembic owns schema migration history. The initial migration idempotently ensures pgvector is enabled; application tables are added with their owning implementation phases.
- Liveness remains independent of database availability. Readiness returns HTTP 503 if PostgreSQL or pgvector is unavailable.
