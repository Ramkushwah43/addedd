# Milestone gap log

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
| Is M3.3 a separately named section? | No separately titled M3.3 section appears in the supplied PDFs; implement the complete listed M3 deliverables. | Avoid inventing scope from an ambiguous label. |
| How should API breaking changes work? | Keep `/v1` stable and introduce a future `/v2` prefix for breaking changes. | Existing clients can adopt a new API version deliberately. |
| How are writes retried safely? | Require persistent idempotency keys bound to canonical request content and route. | Retries do not duplicate a resource or replay a different operation. |
| Which local files can the API access? | Only relative UTF-8 text paths inside named configured workspaces; reject traversal and links. | Request paths cannot escape the allowed folders. |
| What M6 knowledge scope can be verified from this checkout? | The supplied architecture image labels M6 for seed data and the knowledge-base vector store; no actual seed directory or M6-specific PDF is present in this workspace. Implement local document ingestion, vector retrieval, and source attribution, and do not create sample seed content. | Keep M6 traceable to the available architecture while preserving the user's real seed files for later import. |
| Which embedding model/vector database should M6 use? | Use the existing local SQLite database and a deterministic offline 384-dimension feature-hash vectorizer; do not add an unconfigured model download or network dependency. Document that paraphrase quality is limited. | Keep the first M6 implementation runnable offline and make the retrieval limitation visible. |
| Which M6 seed formats are supported? | Accept UTF-8 text, Markdown, CSV, JSON, and JSONL in named knowledge buckets; report PDF and other formats as unsupported without changing the source. | No PDF extraction library or actual seed dataset is currently present. |
