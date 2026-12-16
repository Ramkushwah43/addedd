"""Versioned record repositories, message history, search, restore and retention."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from .database import Database, _now

KINDS = frozenset({"task", "event", "note", "conversation", "workflow", "memory"})


class RepositoryError(RuntimeError):
    """Base class for predictable data-access errors."""


class NotFoundError(RepositoryError):
    """The requested record is absent or deleted."""


class ConflictError(RepositoryError):
    """An optimistic-lock version did not match the current record."""


class LinkedRecordError(RepositoryError):
    """A record is still referenced by another record and cannot be removed."""


class Repository:
    """CRUD facade for M2 entities. Each write and its history snapshot is atomic."""

    def __init__(self, database: Database) -> None:
        self.database = database
        self.database.migrate()

    def create(self, kind: str, payload: Mapping[str, Any], *, record_id: str | None = None) -> dict[str, Any]:
        _check_kind(kind)
        now = _now()
        item_id = record_id or str(uuid.uuid4())
        body = dict(payload)
        body.pop("id", None)
        encoded = _json(body)
        with self.database.connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "INSERT INTO records(kind,id,payload,created_at,updated_at,version) VALUES(?,?,?,?,?,1)",
                    (kind, item_id, encoded, now, now),
                )
                self._history(connection, kind, item_id, 1, "create", body, now)
                self._index(connection, kind, item_id, body)
                connection.commit()
            except sqlite3.IntegrityError as exc:
                connection.rollback()
                raise ConflictError(f"{kind} {item_id!r} already exists or violates a link constraint") from exc
        return self.get(kind, item_id)

    def get(self, kind: str, record_id: str, *, include_deleted: bool = False) -> dict[str, Any]:
        _check_kind(kind)
        sql = "SELECT * FROM records WHERE kind=? AND id=?"
        if not include_deleted:
            sql += " AND deleted_at IS NULL"
        with self.database.connect() as connection:
            row = connection.execute(sql, (kind, record_id)).fetchone()
        if row is None:
            raise NotFoundError(f"{kind} {record_id!r} was not found")
        return _record(row)

    def update(
        self,
        kind: str,
        record_id: str,
        changes: Mapping[str, Any],
        *,
        expected_version: int,
    ) -> dict[str, Any]:
        _check_kind(kind)
        with self.database.connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT * FROM records WHERE kind=? AND id=? AND deleted_at IS NULL",
                    (kind, record_id),
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"{kind} {record_id!r} was not found")
                if row["version"] != expected_version:
                    raise ConflictError(
                        f"stale {kind} {record_id!r}: expected version {expected_version}, current version {row['version']}"
                    )
                body = json.loads(row["payload"])
                body.update(changes)
                body.pop("id", None)
                version = expected_version + 1
                now = _now()
                changed = connection.execute(
                    "UPDATE records SET payload=?,updated_at=?,version=? WHERE kind=? AND id=? AND version=? AND deleted_at IS NULL",
                    (_json(body), now, version, kind, record_id, expected_version),
                ).rowcount
                if changed != 1:
                    raise ConflictError(f"concurrent update detected for {kind} {record_id!r}")
                self._history(connection, kind, record_id, version, "update", body, now)
                self._index(connection, kind, record_id, body)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        return self.get(kind, record_id)

    def list(self, kind: str, *, limit: int = 100, offset: int = 0, include_deleted: bool = False) -> list[dict[str, Any]]:
        _check_kind(kind)
        if not 1 <= limit <= 1000 or offset < 0:
            raise ValueError("limit must be 1..1000 and offset must be non-negative")
        sql = "SELECT * FROM records WHERE kind=?"
        if not include_deleted:
            sql += " AND deleted_at IS NULL"
        sql += " ORDER BY updated_at DESC,id LIMIT ? OFFSET ?"
        with self.database.connect() as connection:
            rows = connection.execute(sql, (kind, limit, offset)).fetchall()
        return [_record(row) for row in rows]

    def add_message(self, conversation_id: str, role: str, content: str, *, message_id: str | None = None) -> dict[str, Any]:
        if not role.strip() or not content.strip():
            raise ValueError("role and content must not be empty")
        self.get("conversation", conversation_id)
        message_id = message_id or str(uuid.uuid4())
        now = _now()
        with self.database.connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                active = connection.execute(
                    "SELECT 1 FROM records WHERE kind='conversation' AND id=? AND deleted_at IS NULL",
                    (conversation_id,),
                ).fetchone()
                if active is None:
                    raise NotFoundError(f"conversation {conversation_id!r} was not found")
                connection.execute(
                    "INSERT INTO messages(id,conversation_id,role,content,created_at) VALUES(?,?,?,?,?)",
                    (message_id, conversation_id, role, content, now),
                )
                connection.execute(
                    "INSERT INTO search_index(kind,record_id,title,body) VALUES('message',?,?,?)",
                    (message_id, conversation_id, content),
                )
                connection.commit()
            except sqlite3.IntegrityError as exc:
                connection.rollback()
                raise ConflictError(f"message {message_id!r} already exists") from exc
            except BaseException:
                connection.rollback()
                raise
        return {"id": message_id, "conversation_id": conversation_id, "role": role, "content": content, "created_at": now}

    def messages(self, conversation_id: str) -> list[dict[str, Any]]:
        self.get("conversation", conversation_id)
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT id,conversation_id,role,content,created_at FROM messages WHERE conversation_id=? ORDER BY created_at,id",
                (conversation_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def link(self, source_kind: str, source_id: str, target_kind: str, target_id: str, relation: str) -> None:
        _check_kind(source_kind)
        _check_kind(target_kind)
        if not relation.strip():
            raise ValueError("relation must not be empty")
        now = _now()
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for linked_kind, linked_id in ((source_kind, source_id), (target_kind, target_id)):
                active = connection.execute(
                    "SELECT 1 FROM records WHERE kind=? AND id=? AND deleted_at IS NULL",
                    (linked_kind, linked_id),
                ).fetchone()
                if active is None:
                    connection.rollback()
                    raise NotFoundError(f"cannot link missing or deleted {linked_kind} {linked_id!r}")
            try:
                connection.execute(
                    "INSERT INTO record_links(source_kind,source_id,target_kind,target_id,relation,created_at) VALUES(?,?,?,?,?,?)",
                    (source_kind, source_id, target_kind, target_id, relation.strip(), now),
                )
                connection.commit()
            except sqlite3.IntegrityError as exc:
                connection.rollback()
                raise RepositoryError("link references a missing/deleted record or already exists") from exc
            except BaseException:
                connection.rollback()
                raise

    def links(self, kind: str, record_id: str) -> list[dict[str, str]]:
        _check_kind(kind)
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT source_kind,source_id,target_kind,target_id,relation FROM record_links WHERE (source_kind=? AND source_id=?) OR (target_kind=? AND target_id=?) ORDER BY relation",
                (kind, record_id, kind, record_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def delete(self, kind: str, record_id: str, *, expected_version: int) -> dict[str, Any]:
        """Soft-delete a record; history and links remain available for restore/audit."""
        current = self.get(kind, record_id)
        if current["version"] != expected_version:
            raise ConflictError(f"stale {kind} {record_id!r}: expected version {expected_version}, current version {current['version']}")
        now = _now()
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE records SET deleted_at=?,updated_at=?,version=version+1 WHERE kind=? AND id=? AND version=? AND deleted_at IS NULL",
                (now, now, kind, record_id, expected_version),
            ).rowcount
            if changed != 1:
                connection.rollback()
                raise ConflictError(f"concurrent delete detected for {kind} {record_id!r}")
            self._history(connection, kind, record_id, expected_version + 1, "delete", current["data"], now)
            connection.execute("DELETE FROM search_index WHERE kind=? AND record_id=?", (kind, record_id))
            if kind == "conversation":
                connection.execute(
                    "DELETE FROM search_index WHERE kind='message' AND record_id IN (SELECT id FROM messages WHERE conversation_id=?)",
                    (record_id,),
                )
            connection.commit()
        return self.get(kind, record_id, include_deleted=True)

    def restore(self, kind: str, record_id: str, *, expected_version: int, version: int | None = None) -> dict[str, Any]:
        """Restore an earlier snapshot as a new version; never rewrites history."""
        _check_kind(kind)
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM records WHERE kind=? AND id=?",
                (kind, record_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise NotFoundError(f"{kind} {record_id!r} was not found")
            if row["version"] != expected_version:
                connection.rollback()
                raise ConflictError(f"stale restore: expected version {expected_version}, current version {row['version']}")
            if version is None:
                historical = connection.execute(
                    "SELECT version,snapshot FROM record_history WHERE kind=? AND record_id=? ORDER BY version DESC LIMIT 1 OFFSET 1",
                    (kind, record_id),
                ).fetchone()
            else:
                historical = connection.execute(
                    "SELECT version,snapshot FROM record_history WHERE kind=? AND record_id=? AND version=?",
                    (kind, record_id, version),
                ).fetchone()
            if historical is None:
                connection.rollback()
                raise NotFoundError(f"no previous version for {kind} {record_id!r}")
            body = json.loads(historical["snapshot"])
            new_version = row["version"] + 1
            now = _now()
            connection.execute(
                "UPDATE records SET payload=?,updated_at=?,version=?,deleted_at=NULL WHERE kind=? AND id=?",
                (_json(body), now, new_version, kind, record_id),
            )
            self._history(connection, kind, record_id, new_version, "restore", body, now)
            self._index(connection, kind, record_id, body)
            if kind == "conversation":
                connection.execute(
                    "DELETE FROM search_index WHERE kind='message' AND record_id IN (SELECT id FROM messages WHERE conversation_id=?)",
                    (record_id,),
                )
                for message in connection.execute(
                    "SELECT id,content FROM messages WHERE conversation_id=? ORDER BY created_at,id", (record_id,)
                ):
                    connection.execute(
                        "INSERT INTO search_index(kind,record_id,title,body) VALUES('message',?,?,?)",
                        (message["id"], record_id, message["content"]),
                    )
            connection.commit()
        return self.get(kind, record_id)

    def history(self, kind: str, record_id: str) -> list[dict[str, Any]]:
        _check_kind(kind)
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT version,operation,snapshot,changed_at FROM record_history WHERE kind=? AND record_id=? ORDER BY sequence",
                (kind, record_id),
            ).fetchall()
        return [{"version": row["version"], "operation": row["operation"], "data": json.loads(row["snapshot"]), "changed_at": row["changed_at"]} for row in rows]

    def search(self, query: str, *, kinds: Iterable[str] = ("note", "task", "message"), limit: int = 25) -> list[dict[str, Any]]:
        """Search notes, tasks and conversation messages with FTS5 syntax."""
        selected = tuple(kinds)
        if not selected or any(k not in {"note", "task", "message"} for k in selected):
            raise ValueError("search kinds may contain only note, task, and message")
        if not 1 <= limit <= 200:
            raise ValueError("limit must be 1..200")
        if not query.strip():
            return []
        placeholders = ",".join("?" for _ in selected)
        with self.database.connect() as connection:
            rows = connection.execute(
                f"SELECT kind,record_id,title,body,bm25(search_index) AS rank FROM search_index WHERE search_index MATCH ? AND kind IN ({placeholders}) ORDER BY rank LIMIT ?",
                (query, *selected, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def prune(self, *, older_than_days: int, kinds: Iterable[str] | None = None, dry_run: bool = True) -> list[dict[str, Any]]:
        """Permanently erase soft-deleted rows older than the stated age.

        Linked targets are protected by RESTRICT. Their history is removed only when
        the parent row is actually eligible for deletion. dry_run defaults to True.
        """
        if older_than_days < 1:
            raise ValueError("older_than_days must be at least 1")
        selected = tuple(kinds) if kinds is not None else tuple(sorted(KINDS))
        if not selected or any(kind not in KINDS for kind in selected):
            raise ValueError("unknown record kind")
        cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).isoformat(timespec="microseconds")
        marks = ",".join("?" for _ in selected)
        with self.database.connect() as connection:
            candidates = connection.execute(
                f"SELECT kind,id,deleted_at FROM records WHERE deleted_at IS NOT NULL AND deleted_at < ? AND kind IN ({marks}) ORDER BY deleted_at",
                (cutoff, *selected),
            ).fetchall()
            pruned: list[dict[str, Any]] = []
            for row in candidates:
                try:
                    connection.execute("BEGIN IMMEDIATE")
                    if not dry_run:
                        if row["kind"] == "conversation":
                            connection.execute(
                                "DELETE FROM search_index WHERE kind='message' AND record_id IN (SELECT id FROM messages WHERE conversation_id=?)",
                                (row["id"],),
                            )
                        connection.execute("DELETE FROM search_index WHERE kind=? AND record_id=?", (row["kind"], row["id"]))
                        connection.execute("DELETE FROM records WHERE kind=? AND id=?", (row["kind"], row["id"]))
                        connection.execute("DELETE FROM record_history WHERE kind=? AND record_id=?", (row["kind"], row["id"]))
                    connection.commit()
                    pruned.append(dict(row))
                except sqlite3.IntegrityError:
                    connection.rollback()
                    continue
        return pruned

    @staticmethod
    def _history(connection: sqlite3.Connection, kind: str, record_id: str, version: int, operation: str, body: Mapping[str, Any], changed_at: str) -> None:
        connection.execute(
            "INSERT INTO record_history(kind,record_id,version,operation,snapshot,changed_at) VALUES(?,?,?,?,?,?)",
            (kind, record_id, version, operation, _json(body), changed_at),
        )

    @staticmethod
    def _index(connection: sqlite3.Connection, kind: str, record_id: str, body: Mapping[str, Any]) -> None:
        connection.execute("DELETE FROM search_index WHERE kind=? AND record_id=?", (kind, record_id))
        if kind not in {"note", "task"}:
            return
        title = str(body.get("title") or body.get("name") or "")
        text = str(body.get("body") or body.get("content") or body.get("description") or "")
        connection.execute(
            "INSERT INTO search_index(kind,record_id,title,body) VALUES(?,?,?,?)",
            (kind, record_id, title, text),
        )


def _check_kind(kind: str) -> None:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of: {', '.join(sorted(KINDS))}")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _record(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "kind": row["kind"],
        "id": row["id"],
        "data": json.loads(row["payload"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "version": row["version"],
        "deleted_at": row["deleted_at"],
    }
