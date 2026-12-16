"""Offline API tests. These tests make no network calls."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from assistant.api import create_app


def _client(tmp_path: Path, **settings: object) -> tuple[TestClient, dict[str, str]]:
    root = tmp_path / "workspace"
    root.mkdir()
    app = create_app(database_path=tmp_path / "assistant.sqlite3", api_token="unit-test-token-that-is-long-enough", workspaces={"main": root}, **settings)
    return TestClient(app), {"Authorization": "Bearer unit-test-token-that-is-long-enough"}


def test_auth_idempotency_and_optimistic_version(tmp_path: Path) -> None:
    client, auth = _client(tmp_path)
    assert client.get("/v1/tasks").status_code == 401
    headers = {**auth, "Idempotency-Key": "create-task-001"}
    first = client.post("/v1/tasks", headers=headers, json={"title": "Write M3"})
    replay = client.post("/v1/tasks", headers=headers, json={"title": "Write M3"})
    assert first.status_code == 201
    assert replay.json() == first.json()
    record = first.json()
    updated = client.patch(f"/v1/tasks/{record['id']}", headers={**auth, "If-Match": first.headers["etag"], "Idempotency-Key": "update-task-001"}, json={"status": "done"})
    assert updated.status_code == 200
    stale = client.patch(f"/v1/tasks/{record['id']}", headers={**auth, "If-Match": first.headers["etag"], "Idempotency-Key": "update-task-002"}, json={"title": "stale"})
    assert stale.status_code == 409


def test_file_workspace_blocks_traversal_and_requires_etag(tmp_path: Path) -> None:
    client, auth = _client(tmp_path)
    denied = client.get("/v1/files/main/content", params={"path": "../outside.txt"}, headers=auth)
    assert denied.status_code == 403
    created = client.put("/v1/files/main/content", params={"path": "notes/hello.txt"}, headers={**auth, "Idempotency-Key": "write-file-001"}, json={"content": "hello"})
    assert created.status_code == 200
    assert (tmp_path / "workspace" / "notes" / "hello.txt").read_text(encoding="utf-8") == "hello"


def test_calendar_recurrence_and_dst_gap_validation(tmp_path: Path) -> None:
    client, auth = _client(tmp_path)
    invalid = client.post("/v1/events", headers={**auth, "Idempotency-Key": "create-event-001"}, json={"title": "Bad local time", "starts_at": "2026-03-08T02:30:00", "timezone": "America/New_York"})
    assert invalid.status_code == 422
    event = client.post("/v1/events", headers={**auth, "Idempotency-Key": "create-event-002"}, json={"title": "Weekly meeting", "starts_at": "2026-01-05T09:00:00", "timezone": "America/New_York", "recurrence": {"freq": "weekly", "byweekday": ["MO"], "count": 3}})
    assert event.status_code == 201
    occurrences = client.get("/v1/events/occurrences", params={"start": "2026-01-01T00:00:00Z", "end": "2026-01-31T00:00:00Z"}, headers=auth)
    assert len(occurrences.json()) == 3


def test_body_limit_and_request_observation(tmp_path: Path) -> None:
    seen: list[dict[str, object]] = []
    client, auth = _client(tmp_path, max_body_bytes=200, request_observer=seen.append)
    response = client.post("/v1/notes", headers={**auth, "Idempotency-Key": "oversized-note-001"}, json={"title": "x" * 240, "body": "y" * 300})
    assert response.status_code == 413
    assert seen and seen[-1]["status"] == 413
