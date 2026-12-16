"""Local document knowledge base with a persisted, deterministic vector index."""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from pathlib import Path
from typing import Any

from assistant.data.database import Database, _now


VECTOR_SIZE = 384
DEFAULT_CHUNK_CHARS = 1200
MAX_DOCUMENT_CHARS = 2_000_000
TOKEN_RE = re.compile(r"[\w]+", re.UNICODE)
_NAMESPACE = uuid.UUID("e96006c4-7cc4-4fa6-9d9e-400796703109")


class KnowledgeError(ValueError):
    """Invalid or unsupported local knowledge input."""


class KnowledgeBase:
    """SQLite backed document store; vector generation never calls the network."""

    def __init__(self, database: Database, *, chunk_chars: int = DEFAULT_CHUNK_CHARS) -> None:
        if not 200 <= chunk_chars <= 8000:
            raise ValueError("chunk_chars must be between 200 and 8000")
        self.database, self.chunk_chars = database, chunk_chars

    def ingest_text(self, source: str, title: str, content: str, *, content_type: str = "text/plain",
                    metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        source, title = _clean_label(source, "source", 1000), _clean_label(title, "title", 300)
        if not isinstance(content, str) or not content.strip():
            raise KnowledgeError("document content must not be empty")
        if len(content) > MAX_DOCUMENT_CHARS:
            raise KnowledgeError("document is larger than the 2,000,000 character limit")
        if not isinstance(content_type, str) or len(content_type) > 120:
            raise KnowledgeError("content_type must be at most 120 characters")
        if metadata is not None and (not isinstance(metadata, dict) or len(metadata) > 32):
            raise KnowledgeError("metadata must be an object with at most 32 fields")
        normalized = content.replace("\r\n", "\n").replace("\r", "\n").strip()
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        document_id = str(uuid.uuid5(_NAMESPACE, source))
        chunks = _split_text(normalized, self.chunk_chars)
        now = _now()
        metadata_json = json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True)
        with self.database.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            prior = con.execute("SELECT id,content_hash,chunk_count FROM knowledge_documents WHERE source=?", (source,)).fetchone()
            if prior is not None and prior["content_hash"] == digest:
                con.rollback()
                return {"id": prior["id"], "source": source, "title": title,
                        "content_hash": digest, "chunk_count": prior["chunk_count"], "unchanged": True}
            con.execute("""INSERT INTO knowledge_documents(id,source,title,content_hash,content_type,content_bytes,chunk_count,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(source) DO UPDATE SET title=excluded.title,
                content_hash=excluded.content_hash,content_type=excluded.content_type,content_bytes=excluded.content_bytes,
                chunk_count=excluded.chunk_count,updated_at=excluded.updated_at""",
                (document_id, source, title, digest, content_type, len(normalized.encode("utf-8")), len(chunks), now, now))
            con.execute("DELETE FROM knowledge_chunks WHERE document_id=?", (document_id,))
            for ordinal, chunk in enumerate(chunks):
                chunk_id = str(uuid.uuid5(_NAMESPACE, f"{document_id}:{ordinal}"))
                vector = _embed(chunk)
                con.execute("INSERT INTO knowledge_chunks(id,document_id,ordinal,content,embedding_json,metadata_json,created_at) VALUES(?,?,?,?,?,?,?)",
                            (chunk_id, document_id, ordinal, chunk, json.dumps(vector, separators=(",", ":")), metadata_json, now))
            con.commit()
        return {"id": document_id, "source": source, "title": title, "content_hash": digest,
                "chunk_count": len(chunks), "unchanged": False}

    def ingest_file(self, path: str | Path, *, source: str | None = None) -> dict[str, Any]:
        input_path = Path(path).expanduser()
        if input_path.is_symlink():
            raise KnowledgeError("symbolic links cannot be ingested")
        file_path = input_path.resolve(strict=True)
        if not file_path.is_file():
            raise KnowledgeError("knowledge source must be a regular file")
        suffix = file_path.suffix.lower()
        supported = {".txt": "text/plain", ".md": "text/markdown", ".csv": "text/csv",
                     ".json": "application/json", ".jsonl": "application/x-ndjson"}
        if suffix not in supported:
            raise KnowledgeError("supported knowledge files are .txt, .md, .csv, .json, and .jsonl")
        if file_path.stat().st_size > MAX_DOCUMENT_CHARS * 4:
            raise KnowledgeError("file is larger than the 2,000,000 character limit")
        try:
            content = file_path.read_text(encoding="utf-8-sig")
        except UnicodeError as exc:
            raise KnowledgeError("knowledge files must contain UTF-8 text") from exc
        return self.ingest_text(source or file_path.name, file_path.name, content, content_type=supported[suffix])

    def search(self, query: str, *, limit: int = 5, min_score: float = 0.05) -> list[dict[str, Any]]:
        if not isinstance(query, str) or not query.strip() or len(query) > 4000:
            raise KnowledgeError("query must contain 1 to 4000 characters")
        if not 1 <= limit <= 20:
            raise KnowledgeError("limit must be between 1 and 20")
        query_vector = _embed(query)
        with self.database.connect() as con:
            rows = con.execute("""SELECT c.id,c.document_id,c.ordinal,c.content,c.embedding_json,c.metadata_json,
                    d.source,d.title,d.content_hash FROM knowledge_chunks c JOIN knowledge_documents d ON d.id=c.document_id""").fetchall()
        query_terms = set(_tokens(query))
        ranked = []
        for row in rows:
            vector = json.loads(row["embedding_json"])
            score = _cosine(query_vector, vector)
            terms = set(_tokens(row["content"]))
            matched_terms = query_terms & terms
            if not matched_terms:
                # Signed feature hashing can produce small random cosine scores;
                # require at least one shared word to suppress collision noise.
                continue
            overlap = len(matched_terms) / max(1, len(query_terms))
            score = 0.8 * score + 0.2 * overlap
            if score >= min_score:
                ranked.append({"chunk_id": row["id"], "document_id": row["document_id"], "ordinal": row["ordinal"],
                               "source": row["source"], "title": row["title"], "content": row["content"],
                               "score": round(score, 6), "metadata": json.loads(row["metadata_json"])})
        ranked.sort(key=lambda item: (-item["score"], item["source"], item["ordinal"]))
        return ranked[:limit]

    def list_documents(self, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        if not 1 <= limit <= 500 or offset < 0:
            raise KnowledgeError("limit must be 1-500 and offset non-negative")
        with self.database.connect() as con:
            rows = con.execute("SELECT id,source,title,content_hash,content_type,content_bytes,chunk_count,created_at,updated_at FROM knowledge_documents ORDER BY source LIMIT ? OFFSET ?", (limit, offset)).fetchall()
        return [dict(row) for row in rows]

    def get_document(self, document_id: str) -> dict[str, Any]:
        with self.database.connect() as con:
            row = con.execute("SELECT id,source,title,content_hash,content_type,content_bytes,chunk_count,created_at,updated_at FROM knowledge_documents WHERE id=?", (document_id,)).fetchone()
        if row is None:
            raise KeyError(document_id)
        return dict(row)

    def delete_document(self, document_id: str) -> bool:
        with self.database.connect() as con:
            cursor = con.execute("DELETE FROM knowledge_documents WHERE id=?", (document_id,))
            return cursor.rowcount > 0

    def stats(self) -> dict[str, int]:
        with self.database.connect() as con:
            row = con.execute("SELECT count(*) AS documents,coalesce(sum(chunk_count),0) AS chunks,coalesce(sum(content_bytes),0) AS content_bytes FROM knowledge_documents").fetchone()
        return dict(row)


def _clean_label(value: str, field: str, maximum: int) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > maximum
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise KnowledgeError(f"{field} must be a non-empty string of at most {maximum} characters")
    return value.strip()


def _split_text(text: str, maximum: int) -> list[str]:
    # Prefer paragraph/sentence boundaries but always split overlong lines.
    chunks: list[str] = []
    current = ""
    for paragraph in re.split(r"\n\s*\n", text):
        paragraph = paragraph.strip()
        while len(paragraph) > maximum:
            if current:
                chunks.append(current)
                current = ""
            cut = paragraph.rfind(" ", 0, maximum + 1)
            cut = cut if cut >= maximum // 2 else maximum
            chunks.append(paragraph[:cut].strip())
            paragraph = paragraph[cut:].strip()
        if not paragraph:
            continue
        if current and len(current) + len(paragraph) + 2 > maximum:
            chunks.append(current)
            current = paragraph
        else:
            current = f"{current}\n\n{paragraph}".strip()
    if current:
        chunks.append(current)
    return chunks


def _tokens(text: str) -> list[str]:
    return [token.casefold() for token in TOKEN_RE.findall(text) if len(token) > 1]


def _embed(text: str) -> list[float]:
    """Create a local signed feature-hash vector from words and adjacent pairs."""
    tokens = _tokens(text)
    features = tokens + [f"{left}_{right}" for left, right in zip(tokens, tokens[1:])]
    vector = [0.0] * VECTOR_SIZE
    for feature in features:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8, person=b"lda-m6-v1").digest()
        index = int.from_bytes(digest[:4], "big") % VECTOR_SIZE
        vector[index] += 1.0 if digest[4] & 1 else -1.0
    norm = math.sqrt(sum(value * value for value in vector))
    return [round(value / norm, 8) for value in vector] if norm else vector


def _cosine(left: list[float], right: list[float]) -> float:
    if len(left) != VECTOR_SIZE or len(right) != VECTOR_SIZE:
        return 0.0
    return max(0.0, sum(a * b for a, b in zip(left, right)))
