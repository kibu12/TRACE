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

The worker and agents are planned components; they are not implemented in Phase 1.

## Technology decisions

| Concern | Initial choice |
|---|---|
| Frontend | React + TypeScript + Vite |
| API | Python + FastAPI |
| Persistence | PostgreSQL |
| Vector search | pgvector |
| Background execution | Separate Python worker (later phase) |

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

Not implemented: database migrations and connection lifecycle, authentication, worker, agent operations, source adapters and report workflow.
