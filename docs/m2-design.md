# M2 design note: SQLite data layer

`assistant.data.Database` owns the local SQLite connection settings and Alembic revision state. Alembic revisions under `alembic/versions/` create or roll back the M2 schema; Alembic's `alembic_version` table records the applied revision. SQLite foreign keys are enabled for every connection, WAL supports concurrent readers, and `BEGIN IMMEDIATE` serializes record writes. SQLite's busy timeout bounds lock waits.

`Repository` stores six named record kinds in a shared JSON-payload table. Every write creates an immutable snapshot in `record_history` in the same transaction. Callers pass `expected_version` to update/delete; a mismatch raises `ConflictError` without changing the row. Restore copies an old snapshot into a new version, preserving the full history.

Record links are explicit. Deleting a source cascades its outgoing links; a target referenced by a link is restricted from physical deletion. Ordinary deletion is soft and retains links/history. Conversation messages cascade with their conversation if physical retention eventually removes it. FTS5 indexes note/task title and body plus message text.

Retention first lists eligible soft-deleted records; `dry_run=True` is the default. Permanent removal deletes history only when the record can be removed without violating a target reference. A database backup uses SQLite's online backup API.

The seed importer reads only four named subfolders and supports JSON, JSONL, and CSV, plus Markdown/text in `notes/`. It resolves each file under the seed root, ignores symlinks, annotates provenance, and derives stable UUIDs for repeat imports. Unsupported formats are reported rather than silently altered or interpreted.
