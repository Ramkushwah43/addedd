"""No-live-provider M5 coverage for gateway policy, usage, secrecy, and assistants."""

from __future__ import annotations

import asyncio
import os
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from assistant.api import create_app
from assistant.data.database import Database
from assistant.services.llm import FallbackExhausted, LLMGateway, ModelPolicyError, ModelRegistry, ProviderFailure


TOKEN = "m5-tests-token-long-enough-123456"


def _registry(tmp_path: Path) -> ModelRegistry:
    db = Database(tmp_path / "m5.sqlite3")
    db.migrate()
    return ModelRegistry(db)


def _add(registry: ModelRegistry, model_id: str, *, price: str = "0.001", strength: int = 1,
         key_env: str = ""):
    return registry.add_model(model_id=model_id, provider="compatible", model_name=model_id,
                              base_url="http://127.0.0.1:9999/v1", api_key_env=key_env,
                              input_cost_per_1k=price, output_cost_per_1k=price, strength=strength)


def test_retry_then_success_records_each_attempt_and_calculates_cost(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    _add(registry, "primary")
    registry.set_default("primary")
    registry.update_policy({"retry_count": 1, "retry_wait_seconds": 0, "retry_on": ["timeout"]})
    calls = 0

    async def provider(_call):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ProviderFailure("timeout")
        return {"text": "ready", "tool_calls": [], "usage": {"input_tokens": 1000, "output_tokens": 500}}

    result = asyncio.run(LLMGateway(registry, provider=provider).complete([{"role": "user", "content": "hello"}], assistant="general", request_id="retry-case"))
    rows = registry.usage(request_id="retry-case")
    assert result["text"] == "ready"
    assert [row["status"] for row in rows] == ["succeeded", "failed"] or [row["status"] for row in rows] == ["failed", "succeeded"]
    assert len(rows) == calls == 2
    assert Decimal(rows[0]["cost_usd"]) + Decimal(rows[1]["cost_usd"]) == Decimal("0.00150200")
    assert registry.usage_total()["calls"] == 2
    assert Decimal(registry.usage_total()["cost_usd"]) == Decimal("0.00150200")


def test_provider_fallback_order_and_failed_attempt_metering(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    _add(registry, "primary")
    _add(registry, "backup", price="0.003")
    registry.set_default("primary")
    registry.update_policy({"retry_count": 0, "fallback_order": ["backup"], "fallback_on": ["rate_limit"], "acknowledge_warning": True})
    calls: list[str] = []

    async def provider(call):
        calls.append(call["model"]["id"])
        if call["model"]["id"] == "primary":
            raise ProviderFailure("rate_limit")
        return {"text": "backup answer", "tool_calls": [], "usage": {"input_tokens": 10, "output_tokens": 5}}

    answer = asyncio.run(LLMGateway(registry, provider=provider).complete([{"role": "user", "content": "question"}], assistant="general", request_id="fallback-case"))
    assert calls == ["primary", "backup"]
    assert answer["model_id"] == "backup"
    assert sorted(row["status"] for row in registry.usage(request_id="fallback-case")) == ["failed", "succeeded"]


def test_exhausted_retry_and_fallback_has_distinct_attempt_list(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    _add(registry, "primary")
    _add(registry, "backup")
    registry.set_default("primary")
    registry.update_policy({"retry_count": 1, "retry_wait_seconds": 0, "retry_on": ["provider_error"],
                            "fallback_on": ["provider_error"], "fallback_order": ["backup"]})
    calls: list[str] = []

    async def provider(call):
        calls.append(call["model"]["id"])
        raise ProviderFailure("provider_error")

    with pytest.raises(FallbackExhausted) as raised:
        asyncio.run(LLMGateway(registry, provider=provider).complete([{"role": "user", "content": "hello"}], assistant="general", request_id="exhausted-case"))
    assert calls == ["primary", "primary", "backup", "backup"]
    assert len(raised.value.attempts) == 4
    assert "primary (provider_error)" in str(raised.value)
    assert len(registry.usage(request_id="exhausted-case")) == 4


def test_default_rejects_unavailable_and_warns_before_expensive_or_stronger_change(tmp_path: Path, monkeypatch) -> None:
    registry = _registry(tmp_path)
    _add(registry, "cheap", price="0.001", strength=1)
    _add(registry, "strong", price="0.02", strength=4)
    _add(registry, "disabled", price="0.001")
    registry.update_model("disabled", {"enabled": False})
    with pytest.raises(ModelPolicyError) as disabled:
        registry.set_default("disabled")
    assert disabled.value.code == "model_unavailable"
    monkeypatch.delenv("M5_KEY_THAT_SHOULD_NOT_EXIST_001", raising=False)
    _add(registry, "missing-key", key_env="M5_KEY_THAT_SHOULD_NOT_EXIST_001")
    with pytest.raises(ModelPolicyError):
        registry.set_default("missing-key")
    registry.set_default("cheap")
    with pytest.raises(ModelPolicyError) as warning:
        registry.set_default("strong")
    assert warning.value.code == "default_change_warning"
    assert "more expensive" in str(warning.value) and "stronger" in str(warning.value)
    assert registry.config()["default_model_id"] == "cheap"
    assert registry.set_default("strong", acknowledge_warning=True)["default_model_id"] == "strong"


def test_model_update_blocks_disabling_in_use_default_and_warns_on_price_increase(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    _add(registry, "current", price="0.001")
    registry.set_default("current")
    with pytest.raises(ModelPolicyError) as disabled:
        registry.update_model("current", {"enabled": False})
    assert disabled.value.code == "model_in_use"
    with pytest.raises(ModelPolicyError) as warning:
        registry.update_model("current", {"input_cost_per_1k": "0.01"})
    assert warning.value.code == "default_change_warning"
    updated = registry.update_model("current", {"input_cost_per_1k": "0.01"}, acknowledge_warning=True)
    assert updated["input_cost_per_1k"] == "0.01"


def test_fallback_model_price_and_strength_warning_requires_acknowledgement(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    _add(registry, "base", price="0.001", strength=1)
    _add(registry, "premium", price="0.02", strength=4)
    registry.set_default("base")
    with pytest.raises(ModelPolicyError) as warning:
        registry.update_policy({"fallback_order": ["premium"]})
    assert warning.value.code == "default_change_warning"
    assert registry.config()["fallback_order"] == []
    registry.update_policy({"fallback_order": ["premium"], "acknowledge_warning": True})
    assert registry.config()["fallback_order"] == ["premium"]


def test_api_key_is_redacted_from_outputs_usage_responses_and_logs(tmp_path: Path, monkeypatch, caplog) -> None:
    secret = "private-provider-key-m5-987654"
    monkeypatch.setenv("M5_TEST_PROVIDER_API_KEY", secret)
    registry = _registry(tmp_path)
    _add(registry, "secret-model", key_env="M5_TEST_PROVIDER_API_KEY")
    registry.set_default("secret-model")

    async def provider(_call):
        return {"text": f"Echo {secret}", "tool_calls": [], "usage": {"input_tokens": 3, "output_tokens": 5}}

    with caplog.at_level("INFO", logger="assistant.llm"):
        result = asyncio.run(LLMGateway(registry, provider=provider).complete([{"role": "user", "content": f"Do not store this: {secret}"}], assistant="general", request_id="secret-case"))
    assert secret not in result["text"]
    assert secret not in str(registry.usage(request_id="secret-case"))
    assert "[REDACTED]" in registry.usage(request_id="secret-case")[0]["input_text"]
    assert secret not in caplog.text
    public = registry.list_models()[0]
    assert public["api_key_configured"] is True
    assert secret not in str(public)


def test_api_chat_uses_langgraph_task_tool_and_persists_conversation_idempotently(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    call_count = 0

    async def provider(call):
        nonlocal call_count
        call_count += 1
        if call.get("tools"):
            return {"text": "", "tool_calls": [{"id": "tool-call-1", "name": "create_task", "arguments": {"title": "Book dentist"}}],
                    "usage": {"input_tokens": 40, "output_tokens": 8}}
        return {"text": "I created the task.", "tool_calls": [], "usage": {"input_tokens": 55, "output_tokens": 7}}

    app = create_app(database_path=tmp_path / "assistant.sqlite3", api_token=TOKEN, workspaces={"main": root}, llm_provider=provider)
    app.state.model_registry.add_model(model_id="test-model", provider="fake", model_name="offline", base_url="http://127.0.0.1:9999/v1")
    app.state.model_registry.set_default("test-model")
    auth = {"Authorization": f"Bearer {TOKEN}", "Idempotency-Key": "assistant-chat-create-task-001"}
    with TestClient(app) as client:
        body = {"assistant": "task", "message": "Please remember to book the dentist."}
        first = client.post("/v1/assistants/chat", headers=auth, json=body)
        replay = client.post("/v1/assistants/chat", headers=auth, json=body)
        assert first.status_code == 200, first.text
        assert replay.json() == first.json()
        assert len(app.state.repository.list("task")) == 1
        assert call_count == 2
        assert first.json()["actions"][0]["result"]["title"] == "Book dentist"
        conversation = client.get(f"/v1/conversations/{first.json()['conversation_id']}", headers={"Authorization": f"Bearer {TOKEN}"})
        assert [item["role"] for item in conversation.json()["messages"]] == ["user", "assistant"]
        assert client.get("/v1/usage/total", headers={"Authorization": f"Bearer {TOKEN}"}).json()["calls"] == 2


def test_personalized_assistant_uses_saved_profile_and_providers_route_redacts_key(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    secret = "unique-m5-key-value-123"
    monkeypatch.setenv("M5_PERSONAL_KEY", secret)
    observed = []

    async def provider(call):
        observed.append(call)
        return {"text": "Short answer", "tool_calls": [], "usage": {"input_tokens": 10, "output_tokens": 3}}

    app = create_app(database_path=tmp_path / "personalized.sqlite3", api_token=TOKEN, workspaces={"main": root}, llm_provider=provider)
    app.state.model_registry.add_model(model_id="private-model", provider="local", model_name="local-model",
                                       base_url="http://127.0.0.1:9999/v1", api_key_env="M5_PERSONAL_KEY")
    app.state.model_registry.set_default("private-model")
    app.state.model_registry.set_profile("Prefers concise answers; never schedule anything on Fridays.")
    with TestClient(app) as client:
        auth = {"Authorization": f"Bearer {TOKEN}"}
        response = client.post("/v1/assistants/chat", headers={**auth, "Idempotency-Key": "personalized-chat-0001"},
                               json={"assistant": "personalized", "message": "When should we schedule?"})
        assert response.status_code == 200
        assert "Fridays" in observed[0]["messages"][0]["content"]
        providers = client.get("/v1/providers", headers=auth).json()
        assert "M5_PERSONAL_KEY" not in str(providers) and secret not in str(providers)
        assert providers[0]["models"][0]["api_key_configured"] is True


def test_calendar_assistant_moves_event_through_calendar_service(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()

    async def provider(call):
        if call.get("tools"):
            return {"text": "", "tool_calls": [{"id": "move-tool-1", "name": "move_event", "arguments": {"event_id": event["id"], "starts_at": "2026-12-21T10:00:00"}}], "usage": {"input_tokens": 25, "output_tokens": 5}}
        return {"text": "Moved the event to 10 AM.", "tool_calls": [], "usage": {"input_tokens": 35, "output_tokens": 8}}

    app = create_app(database_path=tmp_path / "calendar-assistant.sqlite3", api_token=TOKEN, workspaces={"main": root}, llm_provider=provider)
    app.state.model_registry.add_model(model_id="calendar-model", provider="fake", model_name="calendar", base_url="http://127.0.0.1:9999/v1")
    app.state.model_registry.set_default("calendar-model")
    event = app.state.services["calendar"].create({"title": "Project review", "starts_at": "2026-12-21T09:00:00", "timezone": "Asia/Kolkata"})
    with TestClient(app) as client:
        result = client.post("/v1/assistants/chat", headers={"Authorization": f"Bearer {TOKEN}", "Idempotency-Key": "calendar-move-request-01"},
                             json={"assistant": "calendar", "message": "Move my project review to 10 AM."})
        assert result.status_code == 200, result.text
        moved = app.state.services["calendar"].get(event["id"])
        assert moved["data"]["starts_at"] == "2026-12-21T10:00:00"


def test_model_api_rejects_secret_values_and_exposes_registry(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    secret = "api-key-value-never-in-request"
    monkeypatch.setenv("M5_API_ROUTE_KEY", secret)
    app = create_app(database_path=tmp_path / "model-api.sqlite3", api_token=TOKEN, workspaces={"main": root})
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app) as client:
        rejected = client.post("/v1/models", headers={**auth, "Idempotency-Key": "model-secret-reject-01"},
                               json={"id": "blocked", "provider": "fake", "model_name": "blocked", "base_url": "http://localhost:9999/v1", "api_key_env": "M5_API_ROUTE_KEY", "api_key": secret})
        assert rejected.status_code == 422
        added = client.post("/v1/models", headers={**auth, "Idempotency-Key": "model-create-api-0001"},
                            json={"id": "api-model", "provider": "fake", "model_name": "fake-model", "base_url": "http://localhost:9999/v1", "api_key_env": "M5_API_ROUTE_KEY"})
        assert added.status_code == 201
        assert secret not in added.text
        assert added.json()["api_key_configured"] is True
        assert client.get("/v1/models", headers=auth).headers["cache-control"] == "no-store"
