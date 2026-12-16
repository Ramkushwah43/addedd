# M4 design

## Components

`Async API -> SQLite persistent queue -> bounded asyncio worker -> sync handlers`

Database work and import handlers run in `asyncio.to_thread`, keeping the ASGI
event loop available for user requests and streaming. Queue claims use
`BEGIN IMMEDIATE`, ordered by priority and due time. On startup, interrupted
running jobs are returned to queued state or dead-lettered at their attempt
limit. Failed attempts receive capped exponential backoff. Final failures stay
inspectable as `dead` jobs.

## Schedules and missed work

One-off jobs may carry an aware `scheduled_at`. Recurring schedules store local
clock time, IANA timezone, daily/weekly rule and weekdays. The scheduler
materializes occurrences into persistent jobs and advances the schedule using
wall-clock arithmetic. Missing DST-gap times are skipped; ambiguous times use
fold 0. `run_late` runs missed occurrences, `drop` keeps dropped history, and
`merge` coalesces missed instances with a count in the payload.

## Uploads and imports

Upload sessions persist expected size, current byte offset, safe server-chosen
temporary path, and status. Chunks are at most 512 KiB and must match the exact
`Content-Range`; repeating the most recent identical chunk is safe. Finalize
checks UTF-8, JSON syntax when applicable, allowed suffixes, and common
executable/archive signatures before enqueuing an import. Imports read only a
file inside the named workspace, split text into bounded notes, report progress,
and check for cancellation between sections.

## Progress, streaming, and cache behavior

One in-process progress feed fans out queue lifecycle, import, reminder, and
stream events as SSE. Queue state/history persists in SQLite; subscribers may
disconnect independently. A streaming preview emits small SSE chunks and
stops when its client disconnects. Dynamic job/schedule/upload and stream
responses use `Cache-Control: no-store` so clients do not display stale queue
state. Every job transition is logged without credentials or document body.

## Operations

`ASSISTANT_JOB_CONCURRENCY` bounds active background handlers (1–16, default
2). Job kinds currently supported are `reminder`, `daily_briefing`, and safe
text `document_import`. Reminder and briefing delivery is represented on the
progress feed; a later UI/notification layer can consume it.
