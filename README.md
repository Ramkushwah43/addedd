# Local Desktop Assistant - M2 data layer

This workspace adds the Milestone 2 SQLite persistence layer under the same
`src/assistant` Python package used by the project specification. M2 is local-only:
it does not add an HTTP API, LLM gateway, or background worker.

## Setup

Requires Python 3.12 or newer.

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements-lock.txt
python -m pip install -e .
```

## Data layer walkthrough

```powershell
python scripts/demo_m2_data_layer.py
```

`Repository` applies Alembic revisions automatically when it opens the database.
You can also upgrade or downgrade the schema explicitly:

```powershell
$env:ASSISTANT_DB_PATH = (Join-Path (Get-Location) "data\assistant.sqlite3")
alembic upgrade head
alembic downgrade base
```

Downgrading to `base` removes the M2 tables and their data. Back up the database first.

Use the repository directly from Python:

```python
from assistant.data import Database, Repository

store = Repository(Database("data/assistant.sqlite3"))
note = store.create("note", {"title": "Planning", "body": "Review Beacon notes"})
updated = store.update("note", note["id"], {"body": "Review Beacon notes Friday"}, expected_version=1)
```

Supported record kinds are `task`, `event`, `note`, `conversation`, `workflow`, and
`memory`. `Repository.search()` uses SQLite FTS5 for notes, tasks, and conversation
messages. Writes retain snapshots in version history; updates require an expected
version. Deletion is soft by default. Permanent retention pruning is preview-only
unless `dry_run=False` is explicitly supplied.

## Import supplied seed data

When the seed folder is available, it can be imported without changing its files:

```powershell
python scripts/import_seed_m2.py "C:\path\to\seed-data" --database data\assistant.sqlite3
```

The importer reads JSON, JSONL, and CSV from `notes/`, `tasks/`, `calendar/`, and
`conversations/`, plus Markdown and plain-text files from `notes/`. It reports
unsupported formats and malformed files. Stable IDs make repeat imports idempotent.

## Project structure

The data layer follows the supplied project layout: `src/assistant/data`. This
milestone adds only the M2 persistence layer and its setup/demo files. It does not
add later API, agent, or workflow features.

See [M2 plan](docs/m2-plan.md), [M2 design](docs/m2-design.md), and
[M2 gap log](docs/gap-log.md).
