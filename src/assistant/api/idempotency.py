"""Persistent idempotency-key storage for retried write requests."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from assistant.data.database import Database
from assistant.data.repository import ConflictError

from assistant.services.core import InvalidInputError


class IdempotencyManager:
    """Replay completed writes and reject key reuse with a different request."""

    def __init__(self, database: Database, *, pending_timeout: timedelta = timedelta(minutes=10)) -> None:
        self.database = database
        self.pending_timeout = pending_timeout
        self._lock = threading.RLock()

    @staticmethod
    def resource_id(key: str, scope: str) -> str:
        """Stable resource ID lets a retried create recover after a process restart."""
        namespace = uuid.UUID("0ff01f86-11dd-46a4-a911-0d47e41374b9")
        return str(uuid.uuid5(namespace, f"{scope}:{key}"))

    def execute(
        self,
        key: str | None,
        scope: str,
        payload: Mapping[str, Any],
        operation: Callable[[], tuple[dict[str, Any], int]],
    ) -> tuple[dict[str, Any], int, bool]:
        if key is None or not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", key):
            raise InvalidInputError("Idempotency-Key is required and must be 8 to 128 safe characters")
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        request_hash = hashlib.sha256((scope + "\n" + body).encode("utf-8")).hexdigest()
        with self._lock:
            with self.database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT request_hash,status_code,response_json,created_at FROM idempotency_keys WHERE key=? AND scope=?",
                    (key, scope),
                ).fetchone()
                if row is not None:
                    if row["request_hash"] != request_hash:
                        connection.rollback()
                        raise ConflictError("Idempotency-Key was already used for a different request")
                    if row["status_code"] is not None:
                        response = json.loads(row["response_json"])
                        connection.commit()
                        return response, int(row["status_code"]), True
                    created = datetime.fromisoformat(row["created_at"])
                    if datetime.now(timezone.utc) - created <= self.pending_timeout:
                        connection.rollback()
                        raise ConflictError("A request with this Idempotency-Key is still pending")
                    connection.execute("DELETE FROM idempotency_keys WHERE key=? AND scope=?", (key, scope))
                # A key is globally unique per caller, even across endpoints.
                reused = connection.execute(
                    "SELECT scope,request_hash FROM idempotency_keys WHERE key=? LIMIT 1", (key,)
                ).fetchone()
                if reused is not None and (reused["scope"] != scope or reused["request_hash"] != request_hash):
                    connection.rollback()
                    raise ConflictError("Idempotency-Key was already used for a different request")
                connection.execute(
                    "INSERT INTO idempotency_keys(key,scope,request_hash,created_at) VALUES(?,?,?,?)",
                    (key, scope, request_hash, datetime.now(timezone.utc).isoformat()),
                )
                connection.commit()
            try:
                response, status = operation()
                encoded = json.dumps(response, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
                with self.database.connect() as connection:
                    connection.execute(
                        "UPDATE idempotency_keys SET status_code=?,response_json=?,completed_at=? WHERE key=? AND scope=? AND request_hash=?",
                        (status, encoded, datetime.now(timezone.utc).isoformat(), key, scope, request_hash),
                    )
                return response, status, False
            except BaseException:
                with self.database.connect() as connection:
                    connection.execute("DELETE FROM idempotency_keys WHERE key=? AND scope=? AND request_hash=? AND status_code IS NULL", (key, scope, request_hash))
                raise
