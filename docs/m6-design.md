# M6 design: local knowledge and vector retrieval

```text
Seed folders / M4 uploads / authenticated API
                 |
                 v
       KnowledgeBase.ingest_text
       normalize -> chunk -> hash/embed
                 |
                 v
SQLite knowledge_documents + knowledge_chunks
                 |
                 v
AssistantRuntime.search(query, top 4)
                 |
                 v
M5 prompt context with source labels -> shared LLMGateway
```

## Ingestion and updates

`source` is the stable document identity; its UUID is derived from that source.
The normalized UTF-8 content receives a SHA-256 digest. Re-ingesting the same
source and digest is a no-op. Changed content atomically replaces its chunks,
preserving the document ID and source provenance. Chunk IDs are deterministic
by document and ordinal. Deleting a document cascades to all chunks.

The directory importer accepts only named buckets, known text extensions,
regular files below the root, and UTF-8 content. Unsupported files and errors
are listed in the report. Uploads retain M4 path, workspace, and SHA-256
metadata while being added to the index.

## Retrieval and assistant context

Vectors are normalized 384-dimensional signed feature hashes built locally
from case-folded words and adjacent pairs. Search ranks cosine similarity
combined with token overlap. Results include chunk, document, title, source,
score, and metadata. The assistant receives up to four excerpts (capped at
8,000 characters) and returns the matching titles and paths in `sources`.
Excerpt text is explicitly marked as untrusted reference material.

## API

- `POST /v1/knowledge/documents` ingests text; `Idempotency-Key` is required.
- `GET /v1/knowledge/documents` lists document metadata.
- `POST /v1/knowledge/search` returns ranked excerpts.
- `GET /v1/knowledge/stats` reports documents, chunks, and content bytes.
- `DELETE /v1/knowledge/documents/{id}` removes a document and its chunks.

All endpoints require the existing local bearer token. No external vector
database or network connection is used for embedding or retrieval.
