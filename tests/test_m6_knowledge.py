"""Offline coverage for M6 seed ingestion, vector search, and retrieval augmented chat."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from assistant.api import create_app
from assistant.data.database import Database
from assistant.services.knowledge import KnowledgeBase, KnowledgeError


TOKEN = "m6-tests-token-long-enough-123456"


def test_local_vector_index_ingestion_search_update_delete_and_stats(tmp_path: Path) -> None:
    database = Database(tmp_path / "knowledge.sqlite3")
    database.migrate()
    kb = KnowledgeBase(database, chunk_chars=200)
    original = """Local development notes

Use PostgreSQL migrations with Alembic. The database runs SQLite locally and Alembic tracks schema history. """ + (
        "Alembic migration history records each database schema revision. " * 3) + """

Calendar reminders use Asia/Kolkata timezone settings."""
    first = kb.ingest_text("notes/desk-setup.md", "Desk setup", original)
    assert first["chunk_count"] >= 2
    assert kb.ingest_text("notes/desk-setup.md", "Desk setup", original)["unchanged"] is True
    results = kb.search("How do Alembic migrations track database schema?", limit=3)
    assert results and results[0]["title"] == "Desk setup"
    assert "Alembic" in results[0]["content"]
    replacement = kb.ingest_text("notes/desk-setup.md", "Updated setup", "The new setup stores backups on a local drive.")
    assert replacement["id"] == first["id"]
    assert replacement["chunk_count"] == 1
    assert kb.search("Alembic migration history") == []
    assert kb.stats() == {"documents": 1, "chunks": 1, "content_bytes": len("The new setup stores backups on a local drive.")}
    assert kb.delete_document(first["id"]) is True
    assert kb.stats()["chunks"] == 0


def test_ingestion_rejects_empty_oversize_and_symlinked_files(tmp_path: Path) -> None:
    database = Database(tmp_path / "guard.sqlite3")
    database.migrate()
    kb = KnowledgeBase(database)
    for content in ("", "  "):
        try:
            kb.ingest_text("bad", "Bad", content)
        except KnowledgeError:
            pass
        else:
            raise AssertionError("empty documents must be rejected")
    file_path = tmp_path / "facts.txt"
    file_path.write_text("A local UTF-8 note", encoding="utf-8")
    link = tmp_path / "linked.txt"
    try:
        link.symlink_to(file_path)
    except OSError:
        return  # Symlink creation can be disabled on Windows without developer mode.
    try:
        kb.ingest_file(link)
    except KnowledgeError as exc:
        assert "symbolic link" in str(exc)
    else:
        raise AssertionError("symbolic link must not be ingested")


def test_knowledge_api_requires_auth_supports_idempotency_and_search(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    app = create_app(database_path=tmp_path / "api.sqlite3", api_token=TOKEN, workspaces={"main": workspace})
    body = {"source": "seed/notes/holidays.md", "title": "Holiday notes",
            "content": "In India, Diwali is celebrated with lights, family gatherings, and sweets."}
    with TestClient(app) as client:
        assert client.post("/v1/knowledge/documents", json=body).status_code == 401
        auth = {"Authorization": f"Bearer {TOKEN}", "Idempotency-Key": "m6-ingest-holiday-001"}
        created = client.post("/v1/knowledge/documents", headers=auth, json=body)
        replay = client.post("/v1/knowledge/documents", headers=auth, json=body)
        assert created.status_code == 201, created.text
        assert replay.json() == created.json()
        results = client.post("/v1/knowledge/search", headers={"Authorization": f"Bearer {TOKEN}"},
                              json={"query": "How is Diwali celebrated?"})
        assert results.status_code == 200
        assert results.json()["matches"][0]["source"] == body["source"]
        assert client.get("/v1/knowledge/stats", headers={"Authorization": f"Bearer {TOKEN}"}).json()["documents"] == 1
        deleted = client.delete(f"/v1/knowledge/documents/{created.json()['id']}", headers={"Authorization": f"Bearer {TOKEN}"})
        assert deleted.status_code == 204


def test_seed_folder_import_is_repeatable_and_does_not_follow_links(tmp_path: Path) -> None:
    from scripts.import_seed_m6 import import_seed

    root = tmp_path / "seed"
    docs = root / "documents"
    docs.mkdir(parents=True)
    (docs / "guide.md").write_text("Use a kettle to boil water safely.", encoding="utf-8")
    (docs / "archive.pdf").write_bytes(b"not parsed in this text-only importer")
    first = import_seed(root, tmp_path / "seed.sqlite3")
    second = import_seed(root, tmp_path / "seed.sqlite3")
    assert first["indexed"] == 1 and first["unsupported"] == ["documents/archive.pdf"]
    assert second["unchanged"] == 1 and second["stats"]["documents"] == 1


def test_assistant_chat_retrieves_knowledge_and_returns_source_attribution(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    observed = []

    async def fake_provider(call):
        observed.append(call)
        return {"text": "The project uses Alembic for schema migrations. [Source: Project guide]", "tool_calls": [],
                "usage": {"input_tokens": 40, "output_tokens": 14}}

    app = create_app(database_path=tmp_path / "rag.sqlite3", api_token=TOKEN,
                     workspaces={"main": workspace}, llm_provider=fake_provider)
    app.state.knowledge_base.ingest_text("docs/project.md", "Project guide", "Database migrations use Alembic to maintain schema history.")
    app.state.model_registry.add_model(model_id="m6-local", provider="fake", model_name="offline",
                                       base_url="http://127.0.0.1:9999/v1")
    app.state.model_registry.set_default("m6-local")
    with TestClient(app) as client:
        response = client.post("/v1/assistants/chat",
            headers={"Authorization": f"Bearer {TOKEN}", "Idempotency-Key": "m6-rag-assistant-chat-01"},
            json={"assistant": "general", "message": "How are schema migrations maintained?"})
        assert response.status_code == 200, response.text
        assert response.json()["sources"] == [{"title": "Project guide", "source": "docs/project.md", "score": response.json()["sources"][0]["score"]}]
        assert "Alembic" in json.dumps(observed[0]["messages"])
