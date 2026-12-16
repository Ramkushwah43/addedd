# Local Desktop Assistant — Milestones 2 to 6

Python project using the documented `src/assistant` package layout. It includes SQLite persistence, local API/services, background jobs and uploads, the M5 model gateway and assistants, and the M6 local knowledge base with vector retrieval. The API binds to loopback; provider calls happen only after a model is configured.

## Install and run

Requires Python 3.12 or newer. In PowerShell from the project root:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements-lock.txt
python -m pip install -e .
Copy-Item .env.example .env
New-Item -ItemType Directory -Force .\workspace
notepad .env
python -m assistant.api
```

Replace `ASSISTANT_API_TOKEN` with a private random token. Keep `ASSISTANT_WORKSPACES` limited to folders the assistant may access. The server runs at `http://127.0.0.1:8765`; Swagger is at `http://127.0.0.1:8765/docs`.

## Configure an M5 model

Add the provider credential to `.env` under the variable name you will register, for example `OPENAI_API_KEY=...`. The app reads the value from the environment; model registry requests accept only the **environment variable name**, never the key value.

In Swagger, call `POST /v1/models` with a unique id, provider, model name, OpenAI-compatible base URL, key environment variable name, and current per-1,000-token prices. For a local Ollama-compatible server, the shape is:

```json
{
  "id": "local-model",
  "provider": "ollama",
  "model_name": "your-installed-model-tag",
  "base_url": "http://localhost:11434/v1",
  "api_key_env": "",
  "input_cost_per_1k": 0,
  "output_cost_per_1k": 0,
  "strength": 1,
  "enabled": true
}
```

Then set it with `PUT /v1/gateway/default`:

```json
{"model_id":"local-model"}
```

If a change selects a much stronger or more expensive model, the API returns a warning first; repeat with `"acknowledge_warning": true` to confirm. Configure retry counts, retryable failures, fallback failure classes, and fallback model order at `PUT /v1/gateway/config`. `GET /v1/providers`, `/v1/models`, `/v1/usage`, and `/v1/usage/total` show the registry and cost history. Usage records store each attempt's prompt/response, token counts and cost in the local SQLite database; provider keys are not stored or returned.

Chat through `POST /v1/assistants/chat` with an `Idempotency-Key`:

```json
{"assistant":"general","message":"Summarize my open tasks."}
```

Assistant ids are `general`, `personalized`, `calendar`, and `task`. Set saved preferences through `/v1/assistants/profile`. Calendar and task actions use the existing M3 services.

## M4 jobs and uploads

The local worker starts with the API. Queue state persists in SQLite. `ASSISTANT_JOB_CONCURRENCY` bounds the worker count (1–16). Use `/v1/jobs`, `/v1/schedules`, `/v1/progress/stream`, and `/v1/uploads`; upload chunks use sequential `Content-Range` headers and can resume from `GET /v1/uploads/{id}`. Only UTF-8 `.txt`, `.md`, `.csv`, `.json`, and `.jsonl` imports are accepted (up to 50 MiB).

## M2 data layer and seed import

Run `python scripts/demo_m2_data_layer.py` for the M2 walkthrough. When the actual seed folder is available, import it with:

```powershell
python scripts/import_seed_m2.py "C:\path\to\seed-data" --database data\assistant.sqlite3
```

All Alembic revisions apply automatically when the API opens the repository. `alembic downgrade base` removes all milestone tables and data; back up the database first.

## M6 local knowledge base

M4 uploads are added to both the existing notes store and the local knowledge index when their import job completes. Assistants retrieve up to four related excerpts and return their titles and source paths. The built-in 384-dimension vectorizer is deterministic, local, and offline; it combines vector similarity with shared-word overlap. It is a lightweight baseline rather than a neural embedding model, so a paraphrase with no shared terms can be missed.

Manually add text through `POST /v1/knowledge/documents` (Bearer token and `Idempotency-Key` required), search with `POST /v1/knowledge/search`, and inspect `/v1/knowledge/documents` or `/v1/knowledge/stats`. Delete by document ID at `DELETE /v1/knowledge/documents/{id}`. See `/docs` for request schemas.

When the actual seed folder is available, index the supported text files with:

```powershell
python scripts/import_seed_m6.py "C:\path\to\seed-data" --database data\assistant.sqlite3
```

The importer scans `documents/`, `knowledge/`, `knowledge_base/`, `memory/`, `notes/`, `mail/`, `meetings/`, and `chats/`. It accepts UTF-8 `.txt`, `.md`, `.csv`, `.json`, and `.jsonl` files; other formats such as PDF are reported as unsupported and left unchanged. Re-running it updates changed documents without duplicating unchanged ones. It skips symbolic links and does not modify seed files.

## Tests and project structure

Run offline tests (no live model call):

```powershell
python -m pytest
```

Folder tree: [docs/project-structure.md](docs/project-structure.md). Milestone plans/designs are in `docs/`.
