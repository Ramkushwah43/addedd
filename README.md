# Local Desktop Assistant — Milestones 2 to 7

Python project using the documented `src/assistant` package layout. It includes SQLite persistence, local API/services, background jobs and uploads, the M5 model gateway and assistants, the M6 local knowledge base with vector retrieval, and M7 durable specialist agents and long-term memory. The API binds to loopback; provider calls happen only after a model is configured.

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

### Use Anthropic for M5/M7 assistants

Edit the project-root `.env` file (the same folder as `README.md`) and set:

```dotenv
ANTHROPIC_API_KEY=your-real-Anthropic-key
```

Keep the Anthropic key in `.env`, not in Swagger or a request body. In Swagger, **Authorize** with the separate `ASSISTANT_API_TOKEN` value. Restart the API after editing `.env`. In Swagger `POST /v1/models`, configure the Anthropic Messages API:

```json
{
  "id": "anthropic-main",
  "provider": "anthropic",
  "model_name": "your-exact-Anthropic-model-id",
  "base_url": "https://api.anthropic.com",
  "api_key_env": "ANTHROPIC_API_KEY",
  "input_cost_per_1k": "0",
  "output_cost_per_1k": "0",
  "strength": 3,
  "enabled": true
}
```

Replace `model_name` with the exact model identifier enabled on your Anthropic account. Replace the two zero prices with the current USD per 1,000 token rates you want M5 usage reports to use; zero is only suitable when you intentionally do not want cost estimates. Set the model as default through `PUT /v1/gateway/default` with `{"model_id":"anthropic-main"}`. The gateway translates requests to Anthropic's Messages API and keeps the key in the environment.

### Test and authorize the API

1. Start the API with `python -m assistant.api`; open `http://127.0.0.1:8765/docs`.
2. Click **Authorize** and paste only the value of `ASSISTANT_API_TOKEN` from `.env` (do not type the word `Bearer`). Swagger adds the Bearer header for you. Without authorization, protected routes return `401`.
3. In `POST /v1/models`, click **Try it out** and send the Anthropic model JSON above. Enter a new `Idempotency-Key` header such as `anthropic-model-add-0001` when Swagger prompts for it.
4. In `PUT /v1/gateway/default`, set `model_id` to `anthropic-main` and use a different key, for example `anthropic-default-0001`.
5. Try `POST /v1/assistants/chat` with `{"assistant":"general","message":"Reply with a short greeting."}` and a fresh key such as `anthropic-chat-0001`. A successful call returns HTTP `200` and a reply. It makes a real provider request and is billable.

M7 meeting, presentation, and email-draft runs use the same configured default gateway. For example, `POST /v1/agent-runs/email-drafts` accepts `{"recipient":"colleague@example.test","purpose":"Acknowledge the update","message":"The report is ready for review."}` and returns HTTP `202` with a run ID. Poll `GET /v1/agent-runs/{run_id}` for its result; the email assistant stores a draft and never sends it. Every create/resume/replay/branch request needs a fresh `Idempotency-Key` header, 8-128 characters using only letters, digits, `.`, `_`, `:`, or `-`.

### Troubleshoot HTTP 422 and idempotency

The app returns 422 when request validation fails. Check the JSON response: `error.code` and `error.message` identify service-level rejections (for example, `invalid_input` means an idempotency header is missing or malformed); a schema error includes the field location. A missing/invalid Bearer token should return 401, not 422. A valid minimal task request is:

```powershell
$headers = @{ Authorization = "Bearer paste-the-ASSISTANT_API_TOKEN-value-here"; "Idempotency-Key" = "task-create-0001" }
$body = @{ title = "Check the API" } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8765/v1/tasks -Headers $headers -ContentType "application/json" -Body $body
```

For any remaining 422, capture the method/path, JSON body, headers with credentials removed, and complete response body; that is needed to identify the exact request-specific cause. Common causes are an extra JSON property (schemas reject unknown fields), a missing required property, using the API key value instead of the environment-variable name, or an invalid model URL. For `/v1/models`, send `api_key_env: "ANTHROPIC_API_KEY"`; never send an `api_key` property. A key must be 8-128 safe characters. Reusing the same key with the same method, path, and body replays the original response; reusing it for a different body produces HTTP `409`. Use a new key when changing the request. If a provider request fails after valid setup, inspect `/v1/usage` and the response status; `401` from the provider usually means the `.env` key or model access is not configured correctly.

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

## M7 durable agents and long-term memory

M7 adds persisted LangGraph runs for meeting transcript analysis, self-contained HTML presentations, and draft-only email assistance. Runs expose status/events and support resume, replay, branch, compare, cancellation, bounded self-critique, and partial results when optional parallel work fails. Meeting commitments create idempotent tasks. Email drafts are stored locally and never sent. Memory records keep source excerpts and confidence, support deduplication/conflict resolution/expiry/deletion, and automatic capture is off until enabled with `PUT /v1/memory/settings`. Anthropic or another configured gateway default is used for these agent calls.

See `docs/m7-plan.md` for the milestone scope and `/docs` for the complete route schemas.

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

