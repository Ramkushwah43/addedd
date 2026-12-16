"""Offline checks for the persistent M4 queue, schedules, and upload flow."""

from __future__ import annotations

import time
from pathlib import Path

from fastapi.testclient import TestClient

from assistant.api import create_app
from assistant.data.database import Database
from assistant.services.jobs import PersistentJobQueue, ScheduleStore


TOKEN = "unit-test-token-that-is-long-enough"


def _make(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    app = create_app(database_path=tmp_path / "assistant.sqlite3", api_token=TOKEN, workspaces={"main": root})
    return app, root, {"Authorization": f"Bearer {TOKEN}"}


def test_persistent_queue_retries_then_dead_letters(tmp_path: Path) -> None:
    database = Database(tmp_path / "queue.sqlite3")
    database.migrate()
    queue = PersistentJobQueue(database)
    queued = queue.enqueue("unregistered", {"value": 1}, max_attempts=2)
    assert queue.get(queued["id"])["status"] == "queued"
    first = queue.claim()
    assert first and first["attempts"] == 1
    queue.fail(first["id"], "temporary failure", base_delay=0)
    second = queue.claim()
    assert second and second["attempts"] == 2
    queue.fail(second["id"], "permanent failure", base_delay=0)
    assert queue.get(second["id"])["status"] == "dead"


def test_schedule_respects_timezone_and_missed_rule(tmp_path: Path) -> None:
    database = Database(tmp_path / "schedule.sqlite3")
    database.migrate()
    queue = PersistentJobQueue(database)
    schedules = ScheduleStore(database, queue)
    daily = schedules.create("reminder", {"message": "water plants"}, local_time="08:00", timezone_name="Asia/Kolkata", frequency="daily")
    assert daily["timezone"] == "Asia/Kolkata"
    assert daily["missed_policy"] == "run_late"
    assert schedules.disable(daily["id"])["enabled"] is False


def test_resumable_upload_import_and_safe_type_check(tmp_path: Path) -> None:
    app, root, auth = _make(tmp_path)
    with TestClient(app) as client:
        created = client.post("/v1/uploads", headers={**auth, "Idempotency-Key": "upload-create-0001"}, json={"workspace": "main", "filename": "memo.txt", "size": 11})
        assert created.status_code == 201, created.text
        upload_id = created.json()["id"]
        part1_headers = {**auth, "Idempotency-Key": "upload-chunk-0001", "Content-Range": "bytes 0-4/11"}
        part1 = client.put(f"/v1/uploads/{upload_id}/chunk", headers=part1_headers, content=b"hello")
        assert part1.status_code == 200, part1.text
        assert part1.json()["offset"] == 5
        assert client.put(f"/v1/uploads/{upload_id}/chunk", headers=part1_headers, content=b"hello").json()["offset"] == 5
        part2 = client.put(f"/v1/uploads/{upload_id}/chunk", headers={**auth, "Idempotency-Key": "upload-chunk-0002", "Content-Range": "bytes 5-10/11"}, content=b" world")
        assert part2.status_code == 200, part2.text
        finished = client.post(f"/v1/uploads/{upload_id}/finish", headers={**auth, "Idempotency-Key": "upload-finish-0001"})
        assert finished.status_code == 202, finished.text
        job_id = finished.json()["job"]["id"]
        for _ in range(80):
            state = client.get(f"/v1/jobs/{job_id}", headers=auth).json()
            if state["status"] in {"succeeded", "dead", "failed"}:
                break
            time.sleep(0.05)
        assert state["status"] == "succeeded", state
        assert client.get("/v1/notes", headers=auth).json()[0]["data"]["body"] == "hello world"
        assert client.get("/v1/knowledge/stats", headers=auth).json()["documents"] == 1
        rejected = client.post("/v1/uploads", headers={**auth, "Idempotency-Key": "upload-create-0002"}, json={"workspace": "main", "filename": "bad.txt", "size": 2})
        bad_id = rejected.json()["id"]
        client.put(f"/v1/uploads/{bad_id}/chunk", headers={**auth, "Idempotency-Key": "bad-chunk-0001", "Content-Range": "bytes 0-1/2"}, content=b"MZ")
        assert client.post(f"/v1/uploads/{bad_id}/finish", headers={**auth, "Idempotency-Key": "bad-finish-0001"}).status_code == 422


def test_async_stream_is_chunked_and_progress_stream_endpoint_exists(tmp_path: Path) -> None:
    app, _, auth = _make(tmp_path)
    with TestClient(app) as client:
        streamed = client.post("/v1/stream/preview", headers=auth, json={"text": "A long response that is streamed in pieces."})
        assert streamed.status_code == 200
        assert "event: done" in streamed.text
        # The SSE feed remains open until its client disconnects; verify it is mounted.
        assert "/v1/progress/stream" in client.get("/openapi.json").json()["paths"]
