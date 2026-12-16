# Milestone 6 plan: local seed knowledge and retrieval

## Scope and done criteria

Extend the current M1–M5 application with a persistent local knowledge base. The
M6 service accepts UTF-8 text, chunks it, creates local vectors, persists
documents/chunks/metadata in SQLite through Alembic, and retrieves relevant
chunks. The API provides authenticated document ingestion, listing, search,
statistics, and deletion. The M4 resumable-upload worker indexes completed
text uploads. General, personalized, calendar, and task assistants retrieve
relevant excerpts through this service and return source attribution.

Seed import is read-only, repeatable, provenance preserving, and confined to
known knowledge buckets. No seed content is fabricated; the actual seed folder
must be supplied by the project owner.

## Storage and embedding

Migration `0005_m6_knowledge_base` stores document records, chunk text,
metadata, and a normalized 384 element vector. The built-in vectorizer is a
deterministic signed feature hash over words and adjacent word pairs. It runs
offline and requires no embedding model download or API key. Search combines
cosine similarity with token overlap, then returns scored source chunks.

This baseline is local and reproducible, not a neural language embedding:
paraphrases without shared terms can rank poorly. An embedding model can be
added later behind the same vector interface without changing the API or
document provenance schema. Retrieved text is treated as untrusted reference
data in assistant prompts.

## Supported seed data

`scripts/import_seed_m6.py` reads files from `documents/`, `knowledge/`,
`knowledge_base/`, `memory/`, `notes/`, `mail/`, `meetings/`, and `chats/`.
Supported formats are `.txt`, `.md`, `.csv`, `.json`, and `.jsonl`, encoded as
UTF-8. Other formats (including PDF and Office files) are reported and left
untouched. The importer never follows symbolic links, modifies source files,
or scans outside those named buckets. Re-importing an unchanged source does not
duplicate its index.

## Verification

Offline tests cover schema migration, idempotent ingestion, chunking, update and
delete cleanup, ranking, unsupported and unsafe input, seed re-import, API auth,
M4 upload indexing, and retrieval with source attribution in an M5 assistant
call. The model test uses an injected fake provider; it does not contact an
external LLM.
