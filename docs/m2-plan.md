# M2 plan: local data layer

## Risks

- A partial write or concurrent editor could lose or corrupt a record.
- Search or history could expose a deleted record or keep expired material forever.
- An Alembic migration could make an existing database unreadable.
- A seed import could alter source files or duplicate records on rerun.

## Assumptions

- One local user and a local SQLite file; no network database or HTTP API in M2.
- All stored timestamps are UTC ISO 8601 strings.
- Record payloads are JSON objects; domain-specific validation belongs to later service layers.
- Deletion is reversible soft deletion. Permanent pruning requires a stated age and defaults to dry-run.
- M1 chooses the data directory; the repository receives the resolved DB path and does not change it.
- Alembic/SQLAlchemy are the migration tooling; SQLite remains the local storage engine.

## Gaps

- The seed-data directory itself was not present in this workspace. The importer accepts the documented `notes/`, `tasks/`, `calendar/`, and `conversations/` folders when supplied.
- ICS calendar ingestion is reported as unsupported; M2 imports JSON, JSONL, and CSV, plus plain-text/Markdown notes.
- Database rollback to schema version 0 removes all M2 tables and data. Back up first.

## Done when

- All six M2 record types can be created, read, updated, linked, searched where applicable, version-restored, and soft-deleted.
- A stale expected version is rejected atomically.
- Alembic migrations can upgrade and roll back on a temporary database.
- Search covers notes, tasks, and conversation messages with SQLite FTS5.
- Retention is previewable and protects linked targets.
- Seed import is read-only and repeatable.

## Seed role

Use notes, tasks, calendar, and conversations to exercise older records, edits, duplicates, cross-links, search, restore, and retention. The importer records source-relative provenance and stable IDs; it does not edit seed files.
