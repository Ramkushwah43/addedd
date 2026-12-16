# Milestone 4 plan: concurrent work, streaming, and background jobs

## Scope and done criteria

Extend the existing local M2 SQLite and M3 service/API project with responsive
async endpoints, cancelable SSE output, a restart-safe priority queue, bounded
workers, retries/dead letters, per-type missed-work rules, timezone-aware
recurring reminders/briefings, resumable safe imports, one progress feed, and
job lifecycle observability. Keep user records, uploads, and jobs inside the
existing local SQLite/workspace boundaries. M4 must not depend on an LLM or a
remote service.

Done means Alembic upgrades existing M2/M3 databases without data loss; queued
work survives restart; worker concurrency stays configured and bounded; long
imports report progress and honor cancellation; upload chunks resume from the
stored offset and unsafe content is rejected; schedules follow IANA local time
and define late/drop/merge behavior; streaming clients can disconnect without
holding an API worker; and offline tests cover these behaviors.

## Risks and assumptions

- SQLite is the only queue store and one local process is the intended worker
  owner. Atomic claims prevent two processes from claiming one queued row.
- A process crash while an external side effect is in flight can repeat that
  side effect. M4 built-in handlers are local/idempotent; future integrations
  must use the job ID as their idempotency key.
- Uploads are capped at 50 MiB and accept UTF-8 text/JSON/CSV only. They are
  never extracted as archives or executed. M4's import handler stores text as
  notes; richer parsers belong to later milestones.
- DST gap occurrences are skipped; ambiguous local times use the earlier
  occurrence. Schedule input names an IANA zone and is persisted with history.
- A repeating schedule catches up at most 1,000 occurrences per poll. `drop`
  records missed items as dropped, `run_late` queues each, and `merge` queues
  one item with the missed count.

## Verification

Offline tests cover queue retries/dead lettering, time-zone schedules, resumable
uploads and import, content checks, and streaming. Run `python -m pytest` from
the repository root. No seed folder was supplied in this workspace, so test
fixtures are generated in temporary directories and do not invent seed data.
