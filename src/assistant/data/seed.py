"""Read-only importer for the supplied M2 seed folders."""

from __future__ import annotations

import csv
import json
import uuid
from pathlib import Path
from typing import Any

from .repository import ConflictError, Repository

SEED_BUCKETS = {"notes": "note", "tasks": "task", "calendar": "event", "conversations": "conversation"}
NAMESPACE = uuid.UUID("31927208-4fb4-4ad6-9d26-bb80a6476de6")


def import_seed_directory(repository: Repository, seed_root: str | Path) -> dict[str, Any]:
    """Import supported seed files without changing them.

    JSON, JSONL and CSV are read. Unsupported files (including ICS) are reported
    and left untouched. Re-importing the same file is idempotent by stable IDs.
    """
    root = Path(seed_root).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"seed path is not a folder: {root}")
    result: dict[str, Any] = {"created": 0, "skipped_existing": 0, "unsupported": [], "errors": []}
    for bucket, kind in SEED_BUCKETS.items():
        folder = root / bucket
        if not folder.is_dir():
            continue
        for path in sorted(folder.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                resolved = path.resolve(strict=True)
                resolved.relative_to(root)
            except (OSError, ValueError):
                result["errors"].append({"path": str(path.relative_to(root)), "error": "path escapes seed folder"})
                continue
            ext = resolved.suffix.lower()
            supported = {".json", ".jsonl", ".csv"} | ({".md", ".txt"} if kind == "note" else set())
            if ext not in supported:
                result["unsupported"].append(str(resolved.relative_to(root)))
                continue
            try:
                for ordinal, item in enumerate(_read(resolved), start=1):
                    if not isinstance(item, dict):
                        raise ValueError("each imported row must be a JSON object")
                    source_rel = resolved.relative_to(root).as_posix()
                    source_id = str(item.get("id") or item.get("event_id") or item.get("task_id") or ordinal)
                    stable_id = str(uuid.uuid5(NAMESPACE, f"{kind}:{source_rel}:{source_id}"))
                    payload = dict(item)
                    payload["seed_source"] = source_rel
                    payload["seed_source_id"] = source_id
                    try:
                        repository.create(kind, payload, record_id=stable_id)
                        result["created"] += 1
                    except ConflictError:
                        result["skipped_existing"] += 1
                        if kind != "conversation":
                            continue
                    if kind == "conversation":
                        _import_messages(repository, stable_id, payload)
            except (OSError, UnicodeError, json.JSONDecodeError, csv.Error, ValueError) as exc:
                result["errors"].append({"path": str(resolved.relative_to(root)), "error": str(exc)})
    return result


def _read(path: Path) -> list[dict[str, Any]]:
    if path.suffix.lower() in {".md", ".txt"}:
        return [{"title": path.stem, "body": path.read_text(encoding="utf-8-sig")}]
    if path.suffix.lower() == ".json":
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            for key in ("items", "events", "tasks", "notes", "sessions", "conversations", "data"):
                if isinstance(value.get(key), list):
                    return value[key]
            return [value]
        raise ValueError("JSON seed file must contain an object or array")
    if path.suffix.lower() == ".jsonl":
        rows = []
        for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), start=1):
            if line.strip():
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError(f"JSONL line {number} is not an object")
                rows.append(value)
        return rows
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        return [dict(row) for row in csv.DictReader(stream)]


def _import_messages(repository: Repository, conversation_id: str, payload: dict[str, Any]) -> None:
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return
    for number, message in enumerate(messages, start=1):
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or message.get("speaker") or "unknown")
        content = message.get("content") or message.get("text") or message.get("message")
        if not isinstance(content, str) or not content.strip():
            continue
        stable_id = str(uuid.uuid5(NAMESPACE, f"message:{conversation_id}:{number}"))
        try:
            repository.add_message(conversation_id, role[:80], content, message_id=stable_id)
        except ConflictError:
            pass
