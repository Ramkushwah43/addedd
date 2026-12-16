"""Offline M7 coverage for durable runs, specialist assistants, and memory controls."""

from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from assistant.api import create_app
from assistant.data.database import Database
from assistant.services.memory import MemoryStore
from assistant.services.llm import LLMGateway, ModelRegistry


TOKEN = "m7-tests-token-long-enough-123456"
MODEL = {"id": "m7-test", "provider": "fake", "model_name": "offline", "base_url": "http://127.0.0.1:9999/v1"}
MEETING = {"summary": "The team will send a budget update.", "participants": [{"name": "Mia", "statements": ["I will send the budget update."]}],
           "topics": ["budget", "planning"], "commitments": [{"description": "Send budget summary", "owner": "Mia",
           "due_at": None, "statement": "I will send the budget update.", "confidence": 0.92}]}
SLIDES = {"title": "Project Brief", "slides": [{"title": "Budget overview", "bullets": ["Costs remain in plan."], "notes": "", "chart": {"labels": ["Q1", "Q2"], "values": [10, 12]}}]}


def _app(tmp_path: Path, provider):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    app = create_app(database_path=tmp_path / "assistant.sqlite3", api_token=TOKEN,
                     workspaces={"main": workspace}, llm_provider=provider,
                     rate_limit=5000, rate_window_seconds=60)
    app.state.model_registry.add_model(model_id=MODEL["id"], provider=MODEL["provider"],
        model_name=MODEL["model_name"], base_url=MODEL["base_url"])
    app.state.model_registry.set_default(MODEL["id"])
    return app, workspace


def _wait(client: TestClient, auth: dict[str, str], run_id: str, statuses=("succeeded", "partial", "failed")):
    for _ in range(200):
        result = client.get(f"/v1/agent-runs/{run_id}", headers=auth)
        assert result.status_code == 200, result.text
        data = result.json()
        if data["status"] in statuses:
            return data
        time.sleep(0.03)
    raise AssertionError(f"run {run_id} did not finish: {data['status']}")


async def _provider(call):
    assistant = call["assistant"]
    prompt = call["messages"][0]["content"].lower()
    if assistant == "m7_memory_capture":
        output = {"facts": [{"key": "preferred_name", "fact": "The user prefers the name Sam.", "confidence": 0.97}]}
    elif assistant == "m7_meeting":
        if "check fidelity" in prompt:
            output = {"approved": True, "critique": "Speaker and commitment links are explicit."}
        elif "revise the json" in prompt:
            output = MEETING
        else:
            output = MEETING
    elif assistant == "m7_presentation":
        if "check fidelity" in prompt:
            output = {"approved": True, "critique": "Slides are grounded and clear."}
        elif "revise the json" in prompt:
            output = SLIDES
        else:
            output = SLIDES
    elif assistant == "m7_email":
        if "check fidelity" in prompt:
            output = {"approved": True, "critique": "Draft is clear."}
        elif "revise the json" in prompt:
            output = {"subject": "Revised: Follow-up", "body": "Thanks for the update. I will review it tomorrow."}
        else:
            output = {"subject": "Follow-up", "body": "Thanks for the update. I will review it."}
    elif assistant == "m7_memory_capture":
        output = {"facts": [{"key": "preferred_name", "fact": "The user prefers the name Sam.", "confidence": 0.97}]}
    else:
        output = {"text": "A useful answer based on the saved fact."}
    text = json.dumps(output) if isinstance(output, dict) else output
    return {"text": text, "tool_calls": [], "usage": {"input_tokens": 20, "output_tokens": 10}}


def test_meeting_run_extracts_speakers_trends_and_idempotent_commitments(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _provider)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    payload = {"title": "Beacon weekly sync", "transcript": "Mia: I will send the budget update. Team: planning and budget."}
    with TestClient(app) as client:
        first = client.post("/v1/agent-runs/meetings", headers={**auth, "Idempotency-Key": "m7-meeting-start-0001"}, json=payload)
        assert first.status_code == 202, first.text
        result = _wait(client, auth, first.json()["id"])
        assert result["status"] == "succeeded", result
        assert result["result"]["analysis"]["participants"][0]["name"] == "Mia"
        assert result["result"]["meeting"]["created_tasks"] == 1
        assert len(app.state.services["tasks"].list()) == 1
        duplicate = client.post("/v1/agent-runs/meetings", headers={**auth, "Idempotency-Key": "m7-meeting-repeat-0001"}, json=payload)
        assert duplicate.status_code == 202 and duplicate.json()["id"] == result["id"]
        assert len(app.state.services["tasks"].list()) == 1
        commitment = client.get("/v1/meetings/commitments", headers=auth).json()[0]
        assert commitment["owner"] == "Mia" and commitment["status"] == "open"
        closed = client.post(f"/v1/meetings/commitments/{commitment['id']}/complete", headers=auth)
        assert closed.status_code == 200 and closed.json()["status"] == "completed"
        events = client.get(f"/v1/agent-runs/{result['id']}/events", headers=auth).json()["events"]
        assert any(event["type"] == "run.step.completed" for event in events)


def test_presentation_templates_brand_html_and_email_draft_only(tmp_path: Path) -> None:
    app, workspace = _app(tmp_path, _provider)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app) as client:
        parent = client.put("/v1/presentation/templates/base", headers=auth,
            json={"name": "Base", "style": {"background": "#112233", "font_family": "Arial"}})
        assert parent.status_code == 200, parent.text
        child = client.put("/v1/presentation/templates/company", headers=auth,
            json={"name": "Company", "parent_id": "base", "style": {"accent": "#abcdef", "logo_text": "ACME"}})
        assert child.status_code == 200, child.text
        assert child.json()["chain"] == ["base", "company"]
        rules = client.put("/v1/presentation/brand", headers=auth,
            json={"rules": {"email_style": "Friendly, concise, and direct.", "foreground": "#ffffff"}})
        assert rules.status_code == 200
        presentation = client.post("/v1/agent-runs/presentations", headers={**auth, "Idempotency-Key": "m7-presentation-start-001"},
            json={"topic": "Quarterly project update", "workspace": "main", "content": "Budget remains in plan.", "template_id": "company"})
        assert presentation.status_code == 202, presentation.text
        deck = _wait(client, auth, presentation.json()["id"])
        assert deck["status"] == "succeeded", deck
        artifact = workspace / deck["result"]["artifact"]["path"]
        html = artifact.read_text(encoding="utf-8")
        assert "<!doctype html>" in html.lower() and "ACME" in html and "#112233" in html
        assert "<svg" in html and "Project Brief" in html
        assert "<script" not in html.lower() and "https://" not in html
        draft = client.post("/v1/agent-runs/email-drafts", headers={**auth, "Idempotency-Key": "m7-email-start-0001"},
            json={"recipient": "coworker@example.test", "purpose": "Reply politely", "message": "Can you review the report?"})
        assert draft.status_code == 202
        result = _wait(client, auth, draft.json()["id"])
        assert result["status"] == "succeeded" and result["result"]["sent"] is False
        drafts = client.get("/v1/emails/drafts", headers=auth).json()
        assert drafts[0]["sent"] is False and drafts[0]["subject"] == "Follow-up"
        assert not any("send" in getattr(route, "path", "").lower() for route in app.routes)
        assert client.put("/v1/presentation/templates/loop", headers=auth,
            json={"name": "Loop", "parent_id": "loop", "style": {}}).status_code == 422


def test_run_replay_branch_compare_and_single_revision_limit(tmp_path: Path) -> None:
    critique_calls = 0

    async def provider(call):
        nonlocal critique_calls
        assistant = call["assistant"]
        prompt = call["messages"][0]["content"].lower()
        if assistant == "m7_email" and "check fidelity" in prompt:
            critique_calls += 1
            output = {"approved": False, "critique": "Make the promise less definite."} if critique_calls == 1 else {"approved": True, "critique": "Revised once."}
        elif assistant == "m7_email" and "revise the json" in prompt:
            output = {"subject": "Revised: Follow-up", "body": "Thanks. I will review this when I can."}
        elif assistant == "m7_email":
            output = {"subject": "Follow-up", "body": "I will review it tomorrow."}
        else:
            output = {"text": "ok"}
        return {"text": json.dumps(output), "tool_calls": [], "usage": {"input_tokens": 10, "output_tokens": 6}}

    app, _ = _app(tmp_path, provider)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app) as client:
        first = client.post("/v1/agent-runs/email-drafts", headers={**auth, "Idempotency-Key": "m7-run-original-0001"},
            json={"purpose": "Reply", "message": "Please review the report."}).json()
        finished = _wait(client, auth, first["id"])
        assert finished["result"]["draft"]["subject"] == "Revised: Follow-up"
        assert sum(step["name"] == "revision_1" for step in finished["steps"]) == 1
        replay = client.post(f"/v1/agent-runs/{first['id']}/replay", headers={**auth, "Idempotency-Key": "m7-run-replay-00001"}, json={"overrides": {"purpose": "Short reply"}})
        assert replay.status_code == 202
        replayed = _wait(client, auth, replay.json()["id"])
        assert replayed["parent_run_id"] == first["id"]
        branch = client.post(f"/v1/agent-runs/{first['id']}/branch", headers={**auth, "Idempotency-Key": "m7-run-branch-00001"}, json={"overrides": {"purpose": "Warm reply"}})
        assert branch.status_code == 202 and branch.json()["id"] != first["id"]
        branched = _wait(client, auth, branch.json()["id"])
        comparison = client.post("/v1/agent-runs/compare", headers=auth,
            json={"left_run_id": first["id"], "right_run_id": replayed["id"]})
        assert comparison.status_code == 200 and comparison.json()["same_input"] is False
        assert branched["input"]["purpose"] == "Warm reply"


def test_partial_optional_failure_can_resume_from_checkpoint(tmp_path: Path, monkeypatch) -> None:
    app, _ = _app(tmp_path, _provider)
    original_search = app.state.knowledge_base.search
    monkeypatch.setattr(app.state.knowledge_base, "search", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("optional retrieval offline")))
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app) as client:
        start = client.post("/v1/agent-runs/presentations", headers={**auth, "Idempotency-Key": "m7-partial-run-0001"},
            json={"topic": "Project planning", "workspace": "main"}).json()
        partial = _wait(client, auth, start["id"], statuses=("partial", "failed"))
        assert partial["status"] == "partial" and partial["result"]["artifact"]["self_contained"]
        monkeypatch.setattr(app.state.knowledge_base, "search", original_search)
        resumed = client.post(f"/v1/agent-runs/{start['id']}/resume", headers={**auth, "Idempotency-Key": "m7-resume-run-00001"})
        assert resumed.status_code == 202, resumed.text
        complete = _wait(client, auth, start["id"])
        assert complete["status"] == "succeeded"
        assert sum(step["name"] == "presentation_outline" for step in complete["steps"]) == 1


def test_memory_conflicts_evidence_expiry_auto_capture_and_assistant_context(tmp_path: Path) -> None:
    db = Database(tmp_path / "memory.sqlite3")
    db.migrate()
    store = MemoryStore(db)
    first = store.add("preferred_name", "The user prefers the name Sam.", source_type="conversation", source_id="chat-a", excerpt="Call me Sam", confidence=0.8)
    duplicate = store.add("preferred_name", "The user prefers the name Sam.", source_type="conversation", source_id="chat-b", excerpt="Please use Sam", confidence=0.95)
    assert first["id"] == duplicate["id"] and duplicate["confidence"] == 0.95 and len(duplicate["sources"]) == 2
    other = store.add("preferred_name", "The user prefers the name Samantha.", source_type="conversation", source_id="chat-c", confidence=0.7)
    assert other["status"] == "conflict" and store.why(first["id"])["status"] == "conflict"
    resolved = store.resolve("preferred_name", first["id"])
    assert resolved["status"] == "active" and resolved["conflicts"] == []
    assert store.why(first["id"])["sources"][0]["source_id"] == "chat-a"

    async def provider(call):
        if call["assistant"] == "m7_memory_capture":
            output = {"facts": [{"key": "preferred_name", "fact": "The user prefers the name Sam.", "confidence": 0.97}]}
        else:
            output = {"text": "I will call you Sam, as noted in your saved preferences."}
        return {"text": json.dumps(output), "tool_calls": [], "usage": {"input_tokens": 12, "output_tokens": 7}}

    api_root = tmp_path / "api"
    api_root.mkdir()
    app, _ = _app(api_root, provider)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app) as client:
        assert client.put("/v1/memory/settings", headers=auth, json={"auto_capture": True}).json()["auto_capture"] is True
        chat = client.post("/v1/assistants/chat", headers={**auth, "Idempotency-Key": "m7-memory-auto-chat-01"},
                           json={"assistant": "general", "message": "Please call me Sam."})
        assert chat.status_code == 200, chat.text
        assert chat.json()["captured_memory_ids"]
        assert "Sam" in str(client.get("/v1/memory", headers=auth).json())
        followup = client.post("/v1/assistants/chat", headers={**auth, "Idempotency-Key": "m7-memory-recall-chat-01"},
                               json={"assistant": "general", "message": "What name do I prefer?"})
        assert followup.status_code == 200 and followup.json()["memory_sources"]
        assert store.delete(other["id"]) is True
        assert store.delete(first["id"]) is True


def test_anthropic_messages_api_translation_and_model_api_idempotency(tmp_path: Path, monkeypatch) -> None:
    app, _ = _app(tmp_path, _provider)
    secret = "anthropic-key-for-offline-test"
    monkeypatch.setenv("M7_TEST_ANTHROPIC_KEY", secret)
    model = {"id": "claude-test", "provider": "anthropic", "model_name": "claude-test-id",
             "base_url": "https://api.anthropic.com", "api_key_env": "M7_TEST_ANTHROPIC_KEY",
             "input_cost_per_1k": "0", "output_cost_per_1k": "0", "strength": 3, "enabled": True}
    registry = app.state.model_registry
    registry.add_model(model_id=model["id"], **{key: value for key, value in model.items() if key != "id"})

    observed = {}

    class FakeResponse:
        status_code = 200
        def json(self):
            return {"content": [{"type": "text", "text": "I will create the task."},
                                {"type": "tool_use", "id": "tool-1", "name": "create_task", "input": {"title": "Call Maya"}}],
                    "usage": {"input_tokens": 12, "output_tokens": 8}}

    class FakeClient:
        def __init__(self, **_kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *_args): return None
        async def post(self, url, *, json, headers):
            observed.update({"url": url, "json": json, "headers": headers})
            return FakeResponse()

    monkeypatch.setattr("assistant.services.llm.httpx.AsyncClient", FakeClient)
    gateway = LLMGateway(registry)
    result = __import__("asyncio").run(gateway._http_provider({
        "model": registry.get_model("claude-test"), "timeout": 5,
        "messages": [{"role": "system", "content": "Use this tool."}, {"role": "user", "content": "Make a task."}],
        "tools": [{"type": "function", "function": {"name": "create_task", "description": "create", "parameters": {"type": "object", "properties": {"title": {"type": "string"}}}}}],
    }))
    assert observed["url"] == "https://api.anthropic.com/v1/messages"
    assert observed["headers"]["x-api-key"] == secret and observed["headers"]["anthropic-version"]
    assert observed["json"]["system"] == "Use this tool."
    assert observed["json"]["tools"][0]["input_schema"]["type"] == "object"
    assert result["tool_calls"][0]["name"] == "create_task" and result["usage"]["input_tokens"] == 12
    assert secret not in json.dumps(result)

    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app) as client:
        body = {"id": "anthropic-api-model", "provider": "anthropic", "model_name": "claude-api-test-id",
                "base_url": "https://api.anthropic.com", "api_key_env": "M7_TEST_ANTHROPIC_KEY"}
        first = client.post("/v1/models", headers={**auth, "Idempotency-Key": "m7-anthropic-model-01"}, json=body)
        replay = client.post("/v1/models", headers={**auth, "Idempotency-Key": "m7-anthropic-model-01"}, json=body)
        conflict = client.post("/v1/models", headers={**auth, "Idempotency-Key": "m7-anthropic-model-01"},
                               json={**body, "model_name": "different-model"})
        missing_key = client.post("/v1/models", headers=auth, json={**body, "id": "missing-key-model"})
        assert first.status_code == 201 and replay.json() == first.json()
        assert conflict.status_code == 409
        assert missing_key.status_code == 422 and "Idempotency-Key" in missing_key.text
