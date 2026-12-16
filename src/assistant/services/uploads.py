"""Resumable, bounded UTF-8 document uploads stored inside an allowed workspace."""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from pathlib import Path
from typing import Any

from assistant.data.database import Database, _now
from .jobs import JobError, PersistentJobQueue


MAX_UPLOAD = 50 * 1024 * 1024
CHUNK_SIZE = 512 * 1024
ALLOWED_SUFFIXES = {".txt", ".md", ".csv", ".json", ".jsonl"}


class ResumableUploads:
    def __init__(self, database: Database, workspaces: dict[str, str | Path], queue: PersistentJobQueue) -> None:
        self.database, self.queue = database, queue
        self.roots = {name: Path(path).expanduser().resolve(strict=True) for name, path in workspaces.items()}
        self._lock = threading.RLock()

    def create(self, workspace: str, filename: str, expected_size: int) -> dict[str, Any]:
        root = self._root(workspace)
        if (not isinstance(filename, str) or Path(filename).name != filename or "/" in filename
                or "\\" in filename or ".." in filename or "\x00" in filename or len(filename) > 255
                or any(ord(char) < 32 for char in filename)):
            raise JobError("filename must be a plain file name")
        if Path(filename).suffix.lower() not in ALLOWED_SUFFIXES:
            raise JobError("only UTF-8 .txt, .md, .csv, .json, and .jsonl files are accepted")
        if not 1 <= expected_size <= MAX_UPLOAD:
            raise JobError("upload size must be between 1 byte and 50 MiB")
        storage = root / ".assistant_uploads"
        if storage.is_symlink():
            raise JobError("upload storage path cannot be a symbolic link")
        storage.mkdir(exist_ok=True)
        if not storage.resolve().is_relative_to(root):
            raise JobError("upload storage escaped the workspace")
        identifier = str(uuid.uuid4())
        target = storage / f"{identifier}.part"
        target.touch(exist_ok=False)
        now = _now()
        with self.database.connect() as con:
            con.execute("INSERT INTO upload_sessions(id,workspace,filename,expected_size,offset,temp_path,status,created_at,updated_at) VALUES(?,?,?,?,0,?,'uploading',?,?)",
                        (identifier, workspace, filename, expected_size, str(target), now, now))
        return self.get(identifier)

    def get(self, upload_id: str) -> dict[str, Any]:
        with self.database.connect() as con:
            row = con.execute("SELECT * FROM upload_sessions WHERE id=?", (upload_id,)).fetchone()
        if row is None:
            raise KeyError(upload_id)
        return dict(row)

    def append(self, upload_id: str, start: int, total: int, data: bytes) -> dict[str, Any]:
        if not data or len(data) > CHUNK_SIZE:
            raise JobError("each upload chunk must contain 1 byte to 512 KiB")
        with self._lock:
            session = self.get(upload_id)
            if session["status"] != "uploading":
                raise JobError("upload is not accepting chunks")
            if total != session["expected_size"] or start + len(data) > total:
                raise JobError(f"chunk offset mismatch; server expects byte {session['offset']}")
            path = Path(session["temp_path"])
            if path.is_symlink() or not path.resolve().is_relative_to(self._root(session["workspace"]) / ".assistant_uploads"):
                raise JobError("upload path is not allowed")
            if start < session["offset"] and start + len(data) == session["offset"]:
                with path.open("rb") as stream:
                    stream.seek(start)
                    if stream.read(len(data)) == data:
                        return session
            if start != session["offset"]:
                raise JobError(f"chunk offset mismatch; server expects byte {session['offset']}")
            with path.open("r+b") as stream:
                stream.truncate(session["offset"])
                stream.seek(session["offset"])
                stream.write(data)
                stream.flush()
            new_offset = start + len(data)
            with self.database.connect() as con:
                con.execute("UPDATE upload_sessions SET offset=?,updated_at=? WHERE id=? AND offset=? AND status='uploading'",
                            (new_offset, _now(), upload_id, start))
            return self.get(upload_id)

    def finish(self, upload_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        with self._lock:
            session = self.get(upload_id)
            if session["status"] != "uploading" or session["offset"] != session["expected_size"]:
                raise JobError("upload is incomplete or already finalized")
            path = Path(session["temp_path"])
            raw = path.read_bytes()
            suffix = Path(session["filename"]).suffix.lower()
            if _unsafe_signature(raw) or b"\x00" in raw[:8192]:
                self._reject(session, "binary or executable content is not accepted")
                raise JobError("uploaded file failed the content safety check")
            try:
                raw.decode("utf-8-sig")
                if suffix == ".json":
                    json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._reject(session, "file content is not valid UTF-8 or JSON")
                raise JobError("uploaded file failed UTF-8/JSON validation") from exc
            digest = hashlib.sha256(raw).hexdigest()
            relative = f".assistant_uploads/{upload_id}.part"
            job = self.queue.enqueue("document_import", {"workspace": session["workspace"], "path": relative,
                                                          "filename": session["filename"], "upload_id": upload_id,
                                                          "sha256": digest}, priority=0)
            with self.database.connect() as con:
                con.execute("UPDATE upload_sessions SET status='queued',sha256=?,updated_at=? WHERE id=?", (digest, _now(), upload_id))
            return self.get(upload_id), job

    def cancel(self, upload_id: str) -> dict[str, Any]:
        with self._lock:
            session = self.get(upload_id)
            if session["status"] == "uploading":
                Path(session["temp_path"]).unlink(missing_ok=True)
                with self.database.connect() as con:
                    con.execute("UPDATE upload_sessions SET status='cancelled',updated_at=? WHERE id=?", (_now(), upload_id))
            return self.get(upload_id)

    def root(self, workspace: str) -> Path:
        return self._root(workspace)

    def mark_imported(self, upload_id: str) -> None:
        with self.database.connect() as con:
            con.execute("UPDATE upload_sessions SET status='imported',updated_at=? WHERE id=? AND status='queued'", (_now(), upload_id))

    def _root(self, workspace: str) -> Path:
        if workspace not in self.roots:
            raise JobError("workspace is not allowed")
        return self.roots[workspace]

    def _reject(self, session: dict[str, Any], reason: str) -> None:
        Path(session["temp_path"]).unlink(missing_ok=True)
        with self.database.connect() as con:
            con.execute("UPDATE upload_sessions SET status='rejected',updated_at=? WHERE id=?", (_now(), session["id"]))


def _unsafe_signature(raw: bytes) -> bool:
    signatures = (b"MZ", b"\x7fELF", b"#!", b"\xcf\xfa\xed\xfe", b"PK\x03\x04", b"\x1f\x8b")
    return any(raw.startswith(signature) for signature in signatures)
