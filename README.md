# TRACE

**Traceable Research, Analysis, Citation and Evidence**

TRACE is a human-reviewed, evidence-centred research system. Its planned workflow covers research planning, literature retrieval, claim-level verification, contextual conflict analysis, evidence-package approval and audited report generation.

> Phase 2 adds persistent sessions, job orchestration and a separate PostgreSQL worker. Planning stops with a recoverable `AGENT_NOT_CONFIGURED` error. Research agents and the review UI are still planned.

## Architecture

- `frontend/`: React + TypeScript application (Vite).
- `backend/`: FastAPI application and typed API contracts.
- `backend/app/worker/`: database polling, fenced leases, checkpoints and recovery.
- `docs/`: architecture and development documentation.
- `deploy/`: local infrastructure definitions.

PostgreSQL 16 with pgvector stores sessions, jobs and their history. See the [Phase 2 guide](docs/phase-2-orchestration.md) for the state machine, example requests and test commands.

## Prerequisites

- Git
- Node.js 22 LTS (npm included)
- Python 3.13
- Docker Desktop with Docker Compose

Verify installations:

```powershell
git --version
node --version
npm --version
py --version
docker --version
docker compose version
```

## Install Python 3.13 (Windows)

Install the official Python install manager:

```powershell
winget install 9NQ7512CXL7T
```

Close and reopen PowerShell, then install the CPython 3.13 runtime:

```powershell
pymanager install 3.13
pymanager exec -V:3.13 --version
```

The `pymanager` command avoids conflicts with an older `py.exe` launcher already on the machine. Python 3.13 is the project's selected runtime for compatibility with the planned backend and AI ecosystem.

## Local setup (Windows PowerShell)

### 1. Clone the repository

```powershell
git clone https://github.com/kibu12/TRACE.git
cd TRACE
```

### 2. Configure environment

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

The local defaults are suitable for development. Do not put production credentials in this file or commit `.env`.

### 3. Start PostgreSQL with pgvector

```powershell
docker compose -f deploy/docker-compose.yml up -d
docker compose -f deploy/docker-compose.yml ps
```

The default host port is `5433` and the container port is `5432`. The container creates the `vector` extension at startup. Skip this step if the configured PostgreSQL service is already running.

### 4. Start the backend

Open a PowerShell terminal:

```powershell
cd backend
if (-not (Test-Path .venv)) { pymanager exec -V:3.13 -m venv .venv }
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
python -m alembic upgrade head
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

The API, worker and Alembic read `DATABASE_URL` from the environment or `backend/.env`. Ensure it points to your local database. Only `APP_ENV=development` enables the shared local identity. Keep the development server on loopback.

If PowerShell blocks virtual-environment activation, run this once in the current terminal:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

Backend endpoints:

- API health: http://127.0.0.1:8000/health/live
- Readiness: http://127.0.0.1:8000/health/ready
- OpenAPI docs: http://127.0.0.1:8000/docs

### 5. Start the worker

Open another PowerShell terminal at the repository root.

```powershell
cd backend
.\.venv\Scripts\python.exe -m app.worker.run
```

With the worker stopped, queued jobs persist until it restarts. Use the API docs to create a session, then send its `state_version` as `expected_revision` to start it. Supply a distinct `Idempotency-Key` per action.

### 6. Start the frontend

Open another PowerShell terminal at the repository root.

```powershell
cd frontend
npm install
npm run dev
```

Open the Vite URL printed in the terminal (normally http://localhost:5173).

## Useful commands

Frontend:

```powershell
cd frontend
npm run dev
npm run build
npm run lint
```

Backend (with the backend virtual environment activated):

```powershell
cd backend
python -m alembic upgrade head
python -m alembic check
python -m pytest -v
python -m uvicorn app.main:app --reload
```

Stop local database:

```powershell
docker compose -f deploy/docker-compose.yml down
```

Remove local database data (destructive):

```powershell
docker compose -f deploy/docker-compose.yml down -v
```

## Development status

| Phase | Scope | Status |
|---|---|---|
| 1 | Project foundation | Implemented |
| 2 | Job orchestration and worker | Implemented locally |
| 3 | Literature retrieval and passage storage | Planned |
| 4 | Claim verification | Planned |
| 5 | Contextual conflict analysis | Planned |
| 6 | Human review and evidence approval | Planned |
| 7 | Report generation and audit | Planned |
| 8 | Evaluation and deployment | Planned |

## Security baseline

- Keep secrets in untracked environment files or a secret manager.
- The API must enforce authentication and resource ownership before exposing user data.
- Treat retrieved papers and passages as untrusted data, never as instructions.
- Do not send entire source documents to model providers when selected evidence passages are sufficient.
- Do not expose database credentials or provider keys in frontend variables.

See [docs/architecture.md](docs/architecture.md) for the initial system boundaries.
