# Phase 2 orchestration

FastAPI owns session commands, identity and optimistic concurrency. A separate Python process polls PostgreSQL 16 for durable jobs. Both processes use the same SQLAlchemy models and database configuration. The React shell is unchanged.

**Expected result today** — Starting a session queues `PLANNING`. The worker records `FAILED` with `AGENT_NOT_CONFIGURED`. An operator can resume after installing a future handler. Resuming today produces the same explicit error. No agent runs, paper, claim or report is generated.

## Local setup

Run PowerShell from the repository root containing `backend`. For a new checkout, follow the [README](../README.md) to install Python 3.13, create the backend virtual environment and install requirements. Use an existing PostgreSQL 16 instance with pgvector or start the Compose service. Preserve existing environment files.

Set `DATABASE_URL` in the process environment or `backend/.env`. The local target is `127.0.0.1:5433/trace`. Credentials come from that configuration. Run backend commands inside `backend` so settings resolve the correct file.

Only `APP_ENV=development` enables the shared `development:local` subject. Keep it on loopback. Client identity fields are rejected and authorization headers cannot select a subject. All other environments, including an unset environment, return 503 for session routes until token verification exists. Health routes remain independent.

### Migrate and start the API

```powershell
cd backend
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic current
.\.venv\Scripts\python.exe -m alembic check
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

### Start the worker

Open a second terminal at the repository root.

```powershell
cd backend
.\.venv\Scripts\python.exe -m app.worker.run
```

Stop with Ctrl+C. The next worker can recover abandoned leases. Inspect [OpenAPI](http://127.0.0.1:8000/docs), [liveness](http://127.0.0.1:8000/health/live) and [database readiness](http://127.0.0.1:8000/health/ready).

## API contract

All paths below use `/api/v1`. Session IDs are UUIDs. Every POST needs a visible ASCII `Idempotency-Key` of 1–128 characters. Generate a new key for each intended action. Retry the same action with the original key and body.

| Method and path | Request | Response |
|---|---|---|
| POST `/sessions` | `question` (10–2000 characters), optional JSON object `scope` | 201 with `session_id`, state, versions and creation time |
| POST `/sessions/{id}/start` | `expected_revision` | 202 with job ID, session ID, state, versions and status URL |
| GET `/sessions/{id}` | None | 200 with question, scope, limits, state, versions, cancellation flag, timestamps and latest job |
| GET `/sessions/{id}/events` | Optional `cursor` (exclusive, default 0) and `limit` (1–100, default 50) | 200 with ascending `items` and nullable `next_cursor` |
| POST `/sessions/{id}/cancel` | `expected_revision` | 202 with cancelled state, state version and cancellation flag |
| POST `/sessions/{id}/resume` | `expected_revision` | 202 with a new job ID and updated session version |

Send the latest `state_version` as the integer `expected_revision`. It starts at 1 and increments on each state transition. A job's `input_revision` captures the state version after queueing. `evidence_revision` is independent and remains at 1 while there are no evidence changes. Checkpoints, heartbeat renewals and automatic retries do not bump the session version.

A key belongs to one authenticated subject and one concrete action path, including the UUID. The API hashes the validated JSON with sorted keys. PostgreSQL arbitrates concurrent inserts using the existing unique constraint. The response and command commit together. Matching retries replay the original status and body, even after state changes. A different validated payload under that key returns 409. Domain 404 and 409 responses are recorded. Validation errors and infrastructure failures are not cached.

Errors use `detail.code`. A missing or foreign session returns 404. Invalid transitions, stale versions and non-resumable sessions return 409. Invalid bodies, identifiers or missing keys return 422. Database unavailability or missing production authentication returns 503. Lease tokens are internal. Events carry a UUID, integer sequence, actor, type, object reference, structured payload and timestamp. Poll from the last seen sequence when there is no next page.

### Try a session

```powershell
$base = 'http://127.0.0.1:8000/api/v1/sessions'
$createKey = @{ 'Idempotency-Key' = [guid]::NewGuid().ToString() }
$body = @{ question = 'Which observations have been independently replicated?' } | ConvertTo-Json
$s = Invoke-RestMethod -Method Post -Uri $base -Headers $createKey -ContentType application/json -Body $body
$url = "$base/$($s.session_id)"
$startKey = @{ 'Idempotency-Key' = [guid]::NewGuid().ToString() }
$revision = @{ expected_revision = $s.state_version } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "$url/start" -Headers $startKey -ContentType application/json -Body $revision
Invoke-RestMethod -Uri $url | ConvertTo-Json -Depth 6
Invoke-RestMethod -Uri "$url/events" | ConvertTo-Json -Depth 6
```

Repeat either GET to observe worker progress. A queued or running job may be visible before the worker records the configuration error.

## Lifecycle

The repository architecture describes the review gate but does not supply a separate transition matrix. These are the implemented Phase 2 rules. Only creation, start, failure, cancellation and explicit planning recovery are currently reachable through normal operation.

| From | Ordinary next states |
|---|---|
| CREATED | PLANNING |
| PLANNING | NEEDS_CLARIFICATION, RETRIEVING |
| NEEDS_CLARIFICATION | PLANNING |
| RETRIEVING | VERIFYING |
| VERIFYING | RETRIEVING, AWAITING_REVIEW |
| AWAITING_REVIEW | NEEDS_REVISION, GENERATING |
| GENERATING | AUDITING |
| AUDITING | NEEDS_REVISION, COMPLETED |
| NEEDS_REVISION | PLANNING, RETRIEVING, GENERATING |
| FAILED | PLANNING through explicit resume |
| CANCELLED, COMPLETED | None |

An executing stage can also fail. Cancellation is allowed from every state except COMPLETED and CANCELLED. Future human review, evidence approval and report repair commands must enforce their own prerequisites. The transition table alone grants no approval. There is no report write endpoint.

1. Start locks the owned session, checks its version, transitions CREATED to PLANNING and queues one PENDING job in the same transaction.
2. A worker selects one due PENDING or RETRY_WAIT job or an expired RUNNING attempt using `FOR UPDATE SKIP LOCKED` on the joined session and job. It checks the input revision and stage. A claim increments the attempt, installs a fresh UUID token and sets a heartbeat and expiration using database time.
3. The worker commits before dispatch. A pre-dispatch heartbeat and periodic renewals use separate short transactions. Checkpoint and outcome writes lock the session and job, then check token, revision, cancellation, status and expiration against the database clock. An expired token cannot commit even before reclamation.
4. On a transient error or expired lease, the worker appends the attempt outcome. If attempts remain it enters RETRY_WAIT with a random delay between half and all of `min(60, 2^attempt)` seconds. A later poll claims the job with its saved checkpoint. Otherwise the job and session fail. Missing handlers fail immediately without a retry loop.
5. Cancellation revokes the lease and closes any active job in one transaction. It fences late results. Future external calls will need cooperative interruption. Resume requires a failed planning job with active time remaining. It creates a new job with a fresh attempt budget and carries over the last checkpoint. Earlier history remains intact.
6. SUCCEEDED is currently reserved for a development-only infrastructure test job. Its session stays CREATED. There is no public route for submitting test jobs or choosing a stage.

## Persistence and migrations

All five tables use UUID primary keys. PostgreSQL timezone-aware timestamps represent instants. Read and write all durations against the database clock.

| Table | Durable data |
|---|---|
| `research_sessions` | Owner, question, scope, state and evidence versions, limits snapshot, active seconds, cancellation and timestamps |
| `research_jobs` | Session FK, input revision, stage, status, attempts, next run, lease, heartbeat, checkpoint, timing and error |
| `stage_runs` | Job FK and append-only attempt outcome with unique job/attempt key, input and output references and timing |
| `audit_events` | Session FK, ordered sequence, actor, event, object, payload and time |
| `idempotency_records` | Unique owner/path/key, payload digest and response snapshot |

`0001_enable_pgvector` enables the extension. Existing `0002_research_orchestration` creates the tables. `0003_worker_history` retains the original integer event IDs as ordered cursors and adds UUID event IDs, timing fields, a partial unique index for one active job per session, history indexes and triggers rejecting updates or deletes of history and completed sessions.

For an isolated rollback rehearsal, use `python -m alembic downgrade 0002_research_orchestration` followed by `python -m alembic upgrade head`. Stop writers and back up first. Downgrading 0003 removes event UUIDs, timing fields and guards. Re-upgrade generates new UUIDs. Downgrading 0002 drops application tables. The migration test performs the 0003 round trip only in its own schema.

## Settings and limits

Worker defaults are `WORKER_MAX_ATTEMPTS=3`, `WORKER_LEASE_SECONDS=30` and `WORKER_POLL_SECONDS=1`. Heartbeats run every third of the lease duration. Sessions snapshot the following starting values at creation. They are configuration defaults and carry no performance guarantees.

| Environment setting | Default |
|---|---:|
| LIMITS__MAX_SUBQUESTIONS | 5 |
| LIMITS__MAX_SEARCH_QUERIES | 10 |
| LIMITS__MAX_PROCESSED_PAPERS | 20 |
| LIMITS__MAX_CANDIDATE_CLAIMS | 30 |
| LIMITS__MAX_RETRIEVAL_RETRY_ROUNDS | 2 |
| LIMITS__MAX_REPORT_REPAIR_PASSES | 2 |
| LIMITS__MAX_LLM_CALLS | 80 |
| LIMITS__CALL_TIMEOUT_SECONDS | 60 |
| LIMITS__ACTIVE_DEADLINE_SECONDS | 1200 |

The active deadline caps lease renewal across attempts and resumes. An abandoned attempt consumes time through lease expiry. Queue waits, backoff and time after expiry are excluded. Deadline exhaustion prevents resume. Future agent and provider integrations must enforce the remaining operation counts and call timeout. No external research operations are currently dispatched.

## Verification

Run in `backend` with the virtual environment activated. Database tests require `APP_ENV=development`, a loopback PostgreSQL database and schema creation privileges. Each uses a unique temporary schema, migrates it with Alembic, opens independent connections and drops only that schema at teardown. Check for skipped tests when running outside development.

```powershell
python -m pytest -q tests/test_state.py tests/test_health.py
python -m pytest -q tests/test_api.py
python -m pytest -q tests/test_worker.py tests/test_worker_process.py tests/test_migrations.py
python -m pytest -v tests/test_worker.py::test_development_worker_infrastructure
python -m alembic check
cd ..\frontend
npm.cmd run lint
npm.cmd run build
```

The infrastructure probe verifies enqueue, lease, heartbeat, committed checkpoint, successful job outcome and API readback. The separate process test verifies the actual module command on a planning job. Other tests exercise concurrent requests, competing claims, locked rows, cancellation, stale workers, retries, deadlines, ownership and history guards.

## Remaining limitations

Production identity verification, research handlers, human approval, reports and frontend integration remain outstanding. Each worker executes one job at a time. Polling and the heartbeat thread are synchronous. Recovery requires a running worker. Idempotency and history records have no automatic retention policy. Lease checks protect database commits. Future external side effects will also need their own idempotency controls.
