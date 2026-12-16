"""M4 edge-case coverage: persistence, scheduling, capacity, retries, cancellation and SSE."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from assistant.api import create_app
from assistant.data.database import Database, _now
from assistant.services.jobs import JobWorker, PersistentJobQueue, ProgressFeed, ScheduleStore, _next_occurrence


TOKEN = "m4-coverage-token-that-is-long-enough"


def _db(tmp_path: Path):
    database = Database(tmp_path / "queue.sqlite3")
    database.migrate()
    return database, PersistentJobQueue(database)


def test_priority_and_persistence_across_queue_reopen(tmp_path: Path) -> None:
    database, queue = _db(tmp_path)
    low = queue.enqueue("test", {"label": "low"}, priority=-10)
    high = queue.enqueue("test", {"label": "high"}, priority=10)
    reopened = PersistentJobQueue(Database(database.path))
    assert reopened.get(low["id"])["status"] == "queued"
    assert reopened.claim()["id"] == high["id"]


def test_retry_uses_exponential_backoff_and_claim_respects_due_time(tmp_path: Path) -> None:
    _, queue = _db(tmp_path)
    job = queue.enqueue("test", {}, max_attempts=3)
    first = queue.claim()
    queue.fail(first["id"], "transient", base_delay=2)
    deferred = queue.get(job["id"])
    due = datetime.fromisoformat(deferred["available_at"])
    assert 1.5 <= (due - datetime.now(timezone.utc)).total_seconds() <= 2.5
    assert queue.claim() is None
    with queue.database.connect() as con:
        con.execute("UPDATE background_jobs SET available_at=? WHERE id=?", (_now(), job["id"]))
    second = queue.claim()
    queue.fail(second["id"], "transient again", base_delay=2)
    later = queue.get(job["id"])
    assert (datetime.fromisoformat(later["available_at"]) - datetime.now(timezone.utc)).total_seconds() > 3


def test_restart_recovers_running_jobs_and_preserves_dead_limit(tmp_path: Path) -> None:
    _, queue = _db(tmp_path)
    retry_job = queue.enqueue("test", {}, max_attempts=3)
    dead_job = queue.enqueue("test", {}, max_attempts=1, priority=-1)
    # Ensure selected jobs are claimed one at a time by changing priority.
    claimed_retry = queue.claim()
    assert claimed_retry["id"] == retry_job["id"]
    with queue.database.connect() as con:
        con.execute("UPDATE background_jobs SET priority=20 WHERE id=?", (dead_job["id"],))
    claimed_dead = queue.claim()
    assert claimed_dead["id"] == dead_job["id"]
    queue.recover_interrupted()
    assert queue.get(retry_job["id"])["status"] == "queued"
    assert queue.get(dead_job["id"])["status"] == "dead"


def test_queued_job_can_be_cancelled(tmp_path: Path) -> None:
    _, queue = _db(tmp_path)
    job = queue.enqueue("test", {})
    assert queue.cancel(job["id"])["status"] == "cancelled"
    assert queue.claim() is None


def test_missed_schedule_policies_run_drop_and_merge(tmp_path: Path) -> None:
    database, queue = _db(tmp_path)
    schedules = ScheduleStore(database, queue)
    created = {}
    for policy in ("run_late", "drop", "merge"):
        schedule = schedules.create("reminder", {"policy": policy}, local_time="08:00", timezone_name="UTC", frequency="daily", missed_policy=policy)
        created[policy] = schedule
        past = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        with database.connect() as con:
            con.execute("UPDATE job_schedules SET next_run_at=? WHERE id=?", (past, schedule["id"]))
    schedules.enqueue_due()
    jobs = queue.list(limit=20)
    by_policy = {policy: [job for job in jobs if job["payload"].get("policy") == policy] for policy in created}
    assert by_policy["run_late"] and all(job["status"] == "queued" for job in by_policy["run_late"])
    assert by_policy["drop"] and all(job["status"] == "dropped" for job in by_policy["drop"])
    assert len(by_policy["merge"]) == 1
    assert by_policy["merge"][0]["payload"]["merged_missed_count"] >= 2


def test_daily_schedule_skips_nonexistent_dst_local_time() -> None:
    after = datetime(2026, 3, 7, 12, 0, tzinfo=timezone.utc)
    result = _next_occurrence(after, datetime.strptime("02:30", "%H:%M").time(), __import__("zoneinfo").ZoneInfo("America/New_York"), "daily", [])
    assert result.astimezone(__import__("zoneinfo").ZoneInfo("America/New_York")).date().isoformat() == "2026-03-09"


def test_worker_never_exceeds_configured_concurrency(tmp_path: Path) -> None:
    database, queue = _db(tmp_path)
    schedules = ScheduleStore(database, queue)
    for n in range(5):
        queue.enqueue("slow", {"n": n})
    lock = threading.Lock()
    release = threading.Event()
    active = 0
    peak = 0

    def handler(job, report):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        release.wait(2)
        with lock:
            active -= 1
        return {"ok": True}

    worker = JobWorker(queue, schedules, {"slow": handler}, concurrency=2, poll_seconds=0.01)

    async def run_case():
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop))
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with lock:
                if active == 2:
                    break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        with lock:
            assert active == 2 and peak == 2
        release.set()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if all(job["status"] == "succeeded" for job in queue.list(limit=10)):
                break
            await asyncio.sleep(0.02)
        stop.set()
        await task
        assert all(job["status"] == "succeeded" for job in queue.list(limit=10))

    asyncio.run(run_case())


def test_running_job_observes_cancellation(tmp_path: Path) -> None:
    database, queue = _db(tmp_path)
    schedules = ScheduleStore(database, queue)
    job = queue.enqueue("long", {})
    started = threading.Event()

    def handler(_job, report):
        started.set()
        while report(25, "working"):
            time.sleep(0.01)
        return {"cancelled": True}

    worker = JobWorker(queue, schedules, {"long": handler}, concurrency=1, poll_seconds=0.01)

    async def run_case():
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop))
        for _ in range(200):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        queue.cancel(job["id"])
        for _ in range(200):
            if queue.get(job["id"])["status"] == "cancelled":
                break
            await asyncio.sleep(0.01)
        stop.set()
        await task
        assert queue.get(job["id"])["status"] == "cancelled"

    asyncio.run(run_case())


def test_async_job_endpoints_are_idempotent_and_never_cache_queue_state(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    app = create_app(database_path=tmp_path / "api.sqlite3", api_token=TOKEN, workspaces={"main": root})
    headers = {"Authorization": f"Bearer {TOKEN}", "Idempotency-Key": "job-idempotency-0001"}
    with TestClient(app) as client:
        first = client.post("/v1/jobs", headers=headers, json={"kind": "reminder", "payload": {"message": "test"}})
        replay = client.post("/v1/jobs", headers=headers, json={"kind": "reminder", "payload": {"message": "test"}})
        assert first.status_code == 202 and replay.json()["id"] == first.json()["id"]
        assert first.headers["cache-control"] == "no-store"
        conflict = client.post("/v1/jobs", headers=headers, json={"kind": "reminder", "payload": {"message": "different"}})
        assert conflict.status_code == 409
        assert client.get("/v1/jobs", headers={"Authorization": f"Bearer {TOKEN}"}).headers["cache-control"] == "no-store"


def test_api_remains_responsive_during_slow_job_and_cancels_it(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    app = create_app(database_path=tmp_path / "responsive.sqlite3", api_token=TOKEN, workspaces={"main": root})
    started = threading.Event()

    def slow_handler(_job, report):
        started.set()
        while report(10, "working"):
            time.sleep(0.01)
        return {"cancelled": True}

    app.state.job_worker.handlers["reminder"] = slow_handler
    with TestClient(app) as client:
        auth = {"Authorization": f"Bearer {TOKEN}"}
        created = client.post("/v1/jobs", headers={**auth, "Idempotency-Key": "slow-job-create-0001"},
                              json={"kind": "reminder", "payload": {"message": "slow"}})
        assert created.status_code == 202
        assert started.wait(2)
        began = time.perf_counter()
        assert client.get("/healthz").status_code == 200
        assert time.perf_counter() - began < 1
        job_id = created.json()["id"]
        cancelled = client.post(f"/v1/jobs/{job_id}/cancel", headers={**auth, "Idempotency-Key": "slow-job-cancel-0001"})
        assert cancelled.status_code == 200
        for _ in range(100):
            state = client.get(f"/v1/jobs/{job_id}", headers=auth).json()
            if state["status"] == "cancelled":
                break
            time.sleep(0.01)
        assert state["status"] == "cancelled"


def test_schedule_api_validates_and_disables_recurring_briefing(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    app = create_app(database_path=tmp_path / "schedule-api.sqlite3", api_token=TOKEN, workspaces={"main": root})
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app) as client:
        invalid = client.post("/v1/schedules", headers={**auth, "Idempotency-Key": "bad-weekly-sched-01"},
                              json={"kind": "reminder", "payload": {}, "local_time": "08:00", "timezone": "UTC", "frequency": "weekly"})
        assert invalid.status_code == 422
        created = client.post("/v1/schedules", headers={**auth, "Idempotency-Key": "weekly-sched-create-01"},
                              json={"kind": "daily_briefing", "payload": {}, "local_time": "08:00", "timezone": "Asia/Kolkata", "frequency": "weekly", "weekdays": [0, 2, 4], "missed_policy": "merge"})
        assert created.status_code == 201
        schedule_id = created.json()["id"]
        assert client.get("/v1/schedules", headers=auth).headers["cache-control"] == "no-store"
        disabled = client.delete(f"/v1/schedules/{schedule_id}", headers={**auth, "Idempotency-Key": "weekly-sched-disable-01"})
        assert disabled.json()["enabled"] is False


def test_upload_offset_validation_cancel_and_private_storage(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    app = create_app(database_path=tmp_path / "upload-edge.sqlite3", api_token=TOKEN, workspaces={"main": root})
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app) as client:
        bad_type = client.post("/v1/uploads", headers={**auth, "Idempotency-Key": "upload-bad-ext-0001"},
                               json={"workspace": "main", "filename": "virus.exe", "size": 1})
        assert bad_type.status_code == 422
        too_large = client.post("/v1/uploads", headers={**auth, "Idempotency-Key": "upload-size-check-01"},
                                json={"workspace": "main", "filename": "large.txt", "size": 50 * 1024 * 1024 + 1})
        assert too_large.status_code == 422
        created = client.post("/v1/uploads", headers={**auth, "Idempotency-Key": "upload-cancel-create-01"},
                              json={"workspace": "main", "filename": "partial.txt", "size": 20})
        upload_id = created.json()["id"]
        wrong_offset = client.put(f"/v1/uploads/{upload_id}/chunk", headers={**auth, "Idempotency-Key": "upload-wrong-range-01", "Content-Range": "bytes 4-5/20"}, content=b"ab")
        assert wrong_offset.status_code == 409
        hidden = client.get("/v1/files/main/list", headers=auth)
        assert all(item["name"] != ".assistant_uploads" for item in hidden.json())
        cancelled = client.post(f"/v1/uploads/{upload_id}/cancel", headers={**auth, "Idempotency-Key": "upload-cancel-0001"})
        assert cancelled.json()["status"] == "cancelled"


def test_upload_resumes_from_database_after_app_restart(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    db_path = tmp_path / "resume.sqlite3"
    auth = {"Authorization": f"Bearer {TOKEN}"}
    app1 = create_app(database_path=db_path, api_token=TOKEN, workspaces={"main": root})
    with TestClient(app1) as client:
        created = client.post("/v1/uploads", headers={**auth, "Idempotency-Key": "resume-create-0001"},
                              json={"workspace": "main", "filename": "resume.txt", "size": 6})
        upload_id = created.json()["id"]
        first = client.put(f"/v1/uploads/{upload_id}/chunk", headers={**auth, "Idempotency-Key": "resume-chunk-0001", "Content-Range": "bytes 0-2/6"}, content=b"abc")
        assert first.json()["offset"] == 3
    app2 = create_app(database_path=db_path, api_token=TOKEN, workspaces={"main": root})
    with TestClient(app2) as client:
        assert client.get(f"/v1/uploads/{upload_id}", headers=auth).json()["offset"] == 3
        final = client.put(f"/v1/uploads/{upload_id}/chunk", headers={**auth, "Idempotency-Key": "resume-chunk-0002", "Content-Range": "bytes 3-5/6"}, content=b"def")
        assert final.json()["offset"] == 6


def test_invalid_text_and_json_uploads_are_rejected(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    app = create_app(database_path=tmp_path / "bad-content.sqlite3", api_token=TOKEN, workspaces={"main": root})
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app) as client:
        for index, filename, content in ((1, "broken.json", b"{"), (2, "broken.txt", b"\xff")):
            created = client.post("/v1/uploads", headers={**auth, "Idempotency-Key": f"bad-content-create-{index:02}"},
                                  json={"workspace": "main", "filename": filename, "size": len(content)})
            upload_id = created.json()["id"]
            chunk = client.put(f"/v1/uploads/{upload_id}/chunk", headers={**auth, "Idempotency-Key": f"bad-content-chunk-{index:02}", "Content-Range": f"bytes 0-{len(content)-1}/{len(content)}"}, content=content)
            assert chunk.status_code == 200
            result = client.post(f"/v1/uploads/{upload_id}/finish", headers={**auth, "Idempotency-Key": f"bad-content-finish-{index:02}"})
            assert result.status_code == 422


def test_queue_observability_does_not_log_job_payload(tmp_path: Path, caplog) -> None:
    _, queue = _db(tmp_path)
    with caplog.at_level("INFO", logger="assistant.jobs"):
        queue.enqueue("reminder", {"message": "private-value-should-not-appear"})
    assert "private-value-should-not-appear" not in caplog.text
    event = next(record.job_event for record in caplog.records if hasattr(record, "job_event"))
    assert event["type"] == "job.queued"
    assert "message" not in event["job"]


def test_progress_feed_fans_out_events_and_client_can_close(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    app = create_app(database_path=tmp_path / "feed.sqlite3", api_token=TOKEN, workspaces={"main": root})
    with TestClient(app) as client:
        with client.stream("GET", "/v1/progress/stream", headers={"Authorization": f"Bearer {TOKEN}"}) as response:
            lines = response.iter_lines()
            assert next(lines).startswith("event: ready")
            assert next(lines).startswith("data: {}")
            next(lines)  # blank SSE event separator
            app.state.progress_feed.publish({"type": "test.event", "job_id": "abc"})
            assert next(lines) == "event: progress"
            assert '"type": "test.event"' in next(lines)
        assert not app.state.progress_feed.subscribers


def test_stream_stops_generating_after_asgi_client_disconnects(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    app = create_app(database_path=tmp_path / "stream-cancel.sqlite3", api_token=TOKEN, workspaces={"main": root})
    events = []
    app.state.progress_feed.publish = events.append
    body = json.dumps({"text": "x" * 20_000}).encode()
    headers = [
        (b"authorization", f"Bearer {TOKEN}".encode()),
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
    ]
    sent_request = False
    response_bodies = []

    async def receive():
        nonlocal sent_request
        if not sent_request:
            sent_request = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            response_bodies.append(message["body"])

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/v1/stream/preview", "raw_path": b"/v1/stream/preview", "query_string": b"",
        "root_path": "", "headers": headers, "client": ("127.0.0.1", 1234),
        "server": ("127.0.0.1", 8765),
    }
    asyncio.run(asyncio.wait_for(app(scope, receive, send), timeout=3))
    assert any(event["type"] == "stream.cancelled" for event in events)
    assert not response_bodies

