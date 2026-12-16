# M7 Design and API Notes

## Durable run lifecycle

`agent_runs`, `agent_run_steps`, and `agent_run_events` store inputs, status, attempts, outputs, progress events, and parent links in the same SQLite database as earlier milestones. Each M7 start/resume/replay/branch operation requires an idempotency key. LangGraph executes a persisted run through the existing M4 worker queue. Steps are persisted by stable run/step names so interrupted work can reuse completed outputs. Transient errors retry through the queue; optional parallel failures yield a `partial` run and can be resumed. Self-critique can request at most one revision.

## Specialist flows

- Meeting analysis extracts summary, attributed speakers, topics/trends, and commitments. Commitment task IDs are deterministic from transcript hash, owner, and normalized statement, preventing duplicate tasks on reruns.
- Presentation generation runs outline and local research concurrently, applies an inheritable template plus brand rules, critiques the result, and writes one self-contained HTML file under the selected allowed workspace.
- Email assistance creates a stored draft and risk notes. The application has no mail-send tool or route.
- Memory stores facts with confidence and evidence provenance. Similar facts merge, opposing facts remain visible as conflicts until resolved, and expired/deleted facts are excluded from retrieval. Auto-capture defaults off.

## Main routes

- `POST /v1/agent-runs/meetings`, `/presentations`, `/email-drafts` create asynchronous runs (202).
- `GET /v1/agent-runs/{id}` reads run state; `/events` reads its event log.
- `POST /v1/agent-runs/{id}/resume`, `/replay`, `/branch`, `/cancel`; `POST /v1/agent-runs/compare`.
- `GET /v1/meetings`, `/meetings/commitments`, `/emails/drafts` inspect outputs.
- `/v1/presentation/templates` and `/v1/presentation/brand` manage local style settings.
- `/v1/memory` manages facts; `/v1/memory/settings` controls capture.

All routes require the local Bearer token. Mutating routes use the documented idempotency/version preconditions. Anthropic model registration stores `ANTHROPIC_API_KEY` as an environment-variable name; the secret value stays in `.env` and never enters API request bodies or SQLite model registry rows.
