# Milestone 7 plan: durable assistants and user-controlled memory

## Scope and done criteria

Build on M2-M6 without changing the existing `src/assistant` layout. M7 adds
three assistants: a meeting transcript analyzer (speaker-linked minutes,
topics, trends, commitments and idempotent follow-up tasks), a presentation
creator (one self-contained HTML file, chained templates, brand rules, inline
charts/illustrations), and an email assistant that only stores drafts and has
no send capability.

Runs persist inputs, step state, outputs, failures and progress events. They
can recover after process interruption, resume from a checkpoint, replay, fork
a branch with an input/configuration change, and compare results. Independent
analysis steps run concurrently; required-step failures fail the run, while
optional-step failures leave a clearly marked partial result. Temporary LLM
and worker errors use M4 retries; invalid input/outputs are permanent. A
critique may trigger at most one revision.

Long-term facts are stored with source, source type, confidence and optional
expiry. Exact duplicates merge their evidence; differing facts under the same
fact key stay visible as conflicts until the user resolves them. Expired facts
stop influencing assistants. The user can inspect, correct, resolve, restore,
or remove facts and ask why one is believed. Existing assistants may retrieve
only active, unexpired facts matching the current request.

Done means Alembic migration and offline tests cover all three assistants,
meeting rerun deduplication, generated safe HTML, email non-delivery, run
checkpoint/retry/replay/branch/compare behavior, parallel partial failure,
bounded critique, progress events, memory dedupe/conflicts/expiry/user
controls/provenance, and source-grounded memory context. No live provider call
is needed for automated tests.

## Risks, assumptions, and unknowns

- The guide does not prescribe an API schema, HTML design, template names,
  confidence thresholds, retention periods, or meeting transcription format.
  Use versioned JSON request contracts, plain text transcripts, explicit
  confidence values, and optional per-fact expiry; do not infer expiry.
- Task creation and meeting persistence must be idempotent across retries and
  a repeated transcript with a new request key. Derive a stable meeting key
  from normalized transcript content and use stable IDs for extracted tasks.
- Presentation and email content may contain untrusted instructions or private
  data. M7 stores and returns drafts only; it does not email, publish, fetch
  remote resources, or execute generated HTML/JavaScript.
- HTML must escape text and keep CSS/SVG self-contained. Template inheritance
  must reject cycles and invalid parents. Artifacts go only in configured
  workspaces via the existing safe file service.
- A worker can stop during an LLM call. Persist a checkpoint before every
  provider call and after every completed step. Repeating a provider call may
  incur another M5 usage charge, but deterministic post-call side effects do
  not duplicate. M4 job retry limits define the recovery ceiling.
- API output shape and score aggregation are not specified; use concise
  summaries and retain raw per-step records for inspectability.

## Verification approach

Use an injected deterministic provider and a temporary SQLite database/workspace.
Test migration from M6, work restart/recovery, API auth/idempotency, task
dedupe, partial and permanent errors, absence of mail transport, HTML
self-containment, parallel completion, retry bounds, memory provenance and
user controls. Run the full regression suite after M7 tests.
