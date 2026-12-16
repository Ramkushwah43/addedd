# Local Desktop Assistant - Milestones 2 and 3

This project contains the M2 SQLite persistence layer and M3 local service/API
layer under the documented `src/assistant` Python package. The API binds only
to loopback. No remote LLM calls or UI are added.

## Setup

Requires Python 3.12 or newer. In PowerShell:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements-lock.txt
python -m pip install -e .
```

## Run the M3 API

Copy `.env.example` to `.env`, replace the example token with a random secret,
and set the workspace path to a folder you explicitly allow. Then run:

```powershell
Copy-Item .env.example .env
New-Item -ItemType Directory -Force .\workspace
notepad .env
python -m assistant.api
```

The server starts at `http://127.0.0.1:8765`. Visit `/docs` for Swagger. The
`/healthz` endpoint is available without a token. All `/v1` routes require the
configured bearer token. Every write requires a unique `Idempotency-Key`.

Example from another PowerShell window:

```powershell
$token = "paste-the-token-from-.env"
Invoke-RestMethod http://127.0.0.1:8765/healthz
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8765/v1/tasks `
  -Headers @{ Authorization = "Bearer $token"; "Idempotency-Key" = "task-create-0001" } `
  -ContentType "application/json" -Body '{"title":"Review project"}'
```

Fetch a record first and send its `ETag` in `If-Match` for updates and deletes.
File routes accept a workspace name from `ASSISTANT_WORKSPACES` and paths
relative to that configured directory.

## M2 data layer

Run its walkthrough with:

```powershell
python scripts/demo_m2_data_layer.py
```

`Repository` applies Alembic revisions automatically. To upgrade explicitly:

```powershell
$env:ASSISTANT_DB_PATH = (Join-Path (Get-Location) "data\assistant.sqlite3")
alembic upgrade head
```

Downgrading to `base` removes M2 and M3 tables and their data. Back up the
database first.

## Import supplied seed data

When the seed folder is available, import it without changing its files:

```powershell
python scripts/import_seed_m2.py "C:\path\to\seed-data" --database data\assistant.sqlite3
```

The importer reads JSON, JSONL, and CSV from `notes/`, `tasks/`, `calendar/`,
and `conversations/`, plus Markdown and plain text from `notes/`.

## Tests and structure

Install development dependencies and run offline API tests with:

```powershell
python -m pip install -e ".[dev]"
python -m pytest
```

The layout follows the supplied project: `src/assistant/data`,
`src/assistant/services`, and `src/assistant/api`; migrations live under
`alembic/`. See [M2 plan](docs/m2-plan.md), [M2 design](docs/m2-design.md),
[M3 plan](docs/m3-plan.md), [M3 design](docs/m3-design.md), and
[gap log](docs/gap-log.md).
