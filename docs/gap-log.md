# M2 gap log

| Question or gap | Decision | Why |
|---|---|---|
| How does M2 fit M1? | Add the data layer under the same documented `src/assistant` package; keep M1 modules out of this milestone's changes. | M2 should extend the existing assistant project without changing earlier milestone behavior. |
| Where are the real seed files? | Accept a caller-supplied seed root and report missing buckets; do not fabricate or copy PDF examples as seed files. | The reference guide lists a seed directory, but the actual folder has not been supplied in this workspace. |
| Which settings source wins? | Defaults < TOML < `.env` < environment < CLI/per-run override, as documented for M1. | The more explicit local value should win. |
| Which settings can change live? | Log level and request timeout; data path, host, port, and secrets require restart. | Moving active writes between folders is unsafe. |
| What should M1 run events contain? | Timestamp, run ID, fixed event label, status, duration, cost, and numeric measures. | Trace work without saving private content. |
| Which data store belongs to M2? | SQLite for application records; M1 JSONL observability remains separate. | Keep event telemetry separate from user records. |
| How should secrets be stored? | `.env` or environment only; never logs, events, or database. | Prevent accidental disclosure. |
| How are concurrent edits handled? | Optimistic version check plus an atomic SQLite write transaction. | A stale editor gets a clear conflict and cannot silently overwrite a newer version. |
| What are relationship deletion rules? | Soft delete retains history and links; link sources cascade, link targets restrict hard deletion. | Restoring an item should not silently lose its relationships. |
| When is old data erased? | Explicit age threshold, preview by default, and deletion only for soft-deleted records. | Expiry should be visible and reversible until the final prune. |
| Which calendar formats are imported? | JSON, JSONL, and CSV for M2; ICS is listed as unsupported. | Recurrence and timezone semantics belong to the later service milestone. |
