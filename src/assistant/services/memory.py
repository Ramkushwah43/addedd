"""User-controlled long-term facts with provenance, confidence, conflicts, and expiry."""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from assistant.data.database import Database, _now


_NAMESPACE = uuid.UUID("5fa39ca7-6368-4d75-bc27-6502a262a702")
_TOKEN = re.compile(r"[\w]+", re.UNICODE)


class MemoryError(ValueError):
    pass


class MemoryStore:
    def __init__(self, database: Database) -> None:
        self.database = database

    def settings(self) -> dict[str, Any]:
        with self.database.connect() as con:
            row = con.execute("SELECT auto_capture,updated_at FROM assistant_memory_settings WHERE singleton_id=1").fetchone()
        return {"auto_capture": bool(row["auto_capture"]), "updated_at": row["updated_at"]}

    def update_settings(self, enabled: bool) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise MemoryError("auto_capture must be a boolean")
        with self.database.connect() as con:
            con.execute("UPDATE assistant_memory_settings SET auto_capture=?,updated_at=? WHERE singleton_id=1", (int(enabled), _now()))
        return self.settings()

    def add(self, fact_key: str, fact_text: str, *, source_type: str, source_id: str,
            excerpt: str = "", confidence: float = 0.7, expires_at: str | None = None) -> dict[str, Any]:
        fact_key = _field(fact_key, "fact_key", 120).casefold()
        fact_text = _field(fact_text, "fact_text", 2000)
        source_type = _field(source_type, "source_type", 80)
        source_id = _field(source_id, "source_id", 300)
        excerpt = _field(excerpt, "excerpt", 2000, allow_empty=True)
        if not 0 <= confidence <= 1:
            raise MemoryError("confidence must be between 0 and 1")
        if expires_at is not None:
            try:
                parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    raise ValueError
                expires_at = parsed.astimezone(timezone.utc).isoformat()
            except ValueError as exc:
                raise MemoryError("expires_at must be an ISO-8601 timestamp with timezone") from exc
        normalized = " ".join(fact_text.casefold().split())
        identifier = str(uuid.uuid5(_NAMESPACE, f"{fact_key}:{normalized}"))
        now = _now()
        source_id_hash = str(uuid.uuid5(_NAMESPACE, f"source:{identifier}:{source_type}:{source_id}"))
        with self.database.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            prior = con.execute("SELECT * FROM long_term_memories WHERE fact_key=? AND normalized_text=?", (fact_key, normalized)).fetchone()
            if prior is not None:
                identifier = prior["id"]
                con.execute("UPDATE long_term_memories SET confidence=max(confidence,?),expires_at=CASE WHEN expires_at IS NULL THEN ? WHEN ? IS NULL THEN expires_at ELSE min(expires_at,?) END,updated_at=? WHERE id=?",
                            (confidence, expires_at, expires_at, expires_at, now, identifier))
            else:
                conflict = con.execute("SELECT count(*) FROM long_term_memories WHERE fact_key=? AND status IN ('active','conflict')", (fact_key,)).fetchone()[0]
                status = "conflict" if conflict else "active"
                con.execute("INSERT INTO long_term_memories(id,fact_key,fact_text,normalized_text,confidence,status,expires_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                            (identifier, fact_key, fact_text, normalized, confidence, status, expires_at, now, now))
                if conflict:
                    con.execute("UPDATE long_term_memories SET status='conflict',updated_at=? WHERE fact_key=? AND id<>? AND status='active'", (now, fact_key, identifier))
                    con.execute("INSERT INTO memory_audit_events(memory_id,event_type,detail_json,created_at) VALUES(?,?,?,?)",
                                (identifier, "conflict_detected", json.dumps({"fact_key": fact_key}), now))
            con.execute("INSERT OR IGNORE INTO memory_sources(id,memory_id,source_type,source_id,excerpt,confidence,created_at) VALUES(?,?,?,?,?,?,?)",
                        (source_id_hash, identifier, source_type, source_id, excerpt, confidence, now))
            con.execute("INSERT INTO memory_audit_events(memory_id,event_type,detail_json,created_at) VALUES(?,?,?,?)",
                        (identifier, "evidence_merged" if prior is not None else "created", json.dumps({"source_type": source_type, "source_id": source_id}), now))
            con.commit()
        return self.why(identifier)

    def list(self, *, include_inactive: bool = False, limit: int = 200) -> list[dict[str, Any]]:
        if not 1 <= limit <= 500:
            raise MemoryError("limit must be between 1 and 500")
        now = _now()
        with self.database.connect() as con:
            con.execute("UPDATE long_term_memories SET status='expired',updated_at=? WHERE status IN ('active','conflict') AND expires_at IS NOT NULL AND expires_at<=?", (now, now))
            condition = "" if include_inactive else "WHERE status IN ('active','conflict')"
            rows = con.execute(f"SELECT id FROM long_term_memories {condition} ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [self.why(row["id"]) for row in rows]

    def why(self, memory_id: str) -> dict[str, Any]:
        now = _now()
        with self.database.connect() as con:
            con.execute("UPDATE long_term_memories SET status='expired',updated_at=? WHERE id=? AND status IN ('active','conflict') AND expires_at IS NOT NULL AND expires_at<=?", (now, memory_id, now))
            row = con.execute("SELECT * FROM long_term_memories WHERE id=?", (memory_id,)).fetchone()
            if row is None:
                raise KeyError(memory_id)
            sources = con.execute("SELECT source_type,source_id,excerpt,confidence,created_at FROM memory_sources WHERE memory_id=? ORDER BY created_at", (memory_id,)).fetchall()
            siblings = con.execute("SELECT id,fact_text,confidence,status FROM long_term_memories WHERE fact_key=? AND status IN ('active','conflict') ORDER BY created_at", (row["fact_key"],)).fetchall()
        return {**dict(row), "sources": [dict(source) for source in sources],
                "conflicts": [dict(item) for item in siblings if item["id"] != memory_id],
                "why": f"Recorded from {len(sources)} source(s); confidence {row['confidence']:.2f}; status {row['status']}."}

    def relevant(self, query: str, *, limit: int = 6) -> list[dict[str, Any]]:
        query_terms = {item.casefold() for item in _TOKEN.findall(query) if len(item) > 1}
        facts = self.list(limit=500)
        ranked = []
        for fact in facts:
            if fact["status"] != "active":
                continue
            fact_terms = {item.casefold() for item in _TOKEN.findall(fact["fact_text"]) if len(item) > 1}
            common = query_terms & fact_terms
            if common:
                ranked.append((len(common) / max(1, len(query_terms)), fact))
        ranked.sort(key=lambda item: (-item[0], -item[1]["confidence"], item[1]["id"]))
        return [fact for _score, fact in ranked[:limit]]

    def resolve(self, fact_key: str, selected_id: str) -> dict[str, Any]:
        fact_key = _field(fact_key, "fact_key", 120).casefold()
        now = _now()
        with self.database.connect() as con:
            selected = con.execute("SELECT id FROM long_term_memories WHERE id=? AND fact_key=? AND status='conflict'", (selected_id, fact_key)).fetchone()
            if selected is None:
                raise KeyError(selected_id)
            con.execute("UPDATE long_term_memories SET status=CASE WHEN id=? THEN 'active' ELSE 'superseded' END,updated_at=? WHERE fact_key=? AND status IN ('active','conflict')", (selected_id, now, fact_key))
            con.execute("INSERT INTO memory_audit_events(memory_id,event_type,detail_json,created_at) VALUES(?,?,?,?)", (selected_id, "conflict_resolved", json.dumps({"fact_key": fact_key}), now))
        return self.why(selected_id)

    def delete(self, memory_id: str) -> bool:
        now = _now()
        with self.database.connect() as con:
            exists = con.execute("SELECT 1 FROM long_term_memories WHERE id=?", (memory_id,)).fetchone()
            if not exists:
                return False
            con.execute("INSERT INTO memory_audit_events(memory_id,event_type,detail_json,created_at) VALUES(?,?,?,?)", (memory_id, "user_deleted", "{}", now))
            con.execute("DELETE FROM long_term_memories WHERE id=?", (memory_id,))
        return True

    def auto_capture_enabled(self) -> bool:
        return self.settings()["auto_capture"]


def _field(value: str, label: str, maximum: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > maximum or (not allow_empty and not value.strip()) or any(ord(char) < 32 for char in value):
        raise MemoryError(f"{label} is invalid or too long")
    return value.strip()
