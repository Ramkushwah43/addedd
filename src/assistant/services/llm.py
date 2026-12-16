"""M5 local model registry and single LangChain-backed LLM gateway."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any
from urllib.parse import urlparse

import httpx
from langchain_core.runnables import RunnableLambda

from assistant.data.database import Database, _now


log = logging.getLogger("assistant.llm")
FAILURES = {"timeout", "rate_limit", "provider_error", "invalid_response", "credentials"}
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{1,127}$")
ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,127}$")


class ModelPolicyError(ValueError):
    def __init__(self, code: str, message: str, *, warning: str | None = None) -> None:
        super().__init__(message)
        self.code, self.warning = code, warning


class ProviderFailure(RuntimeError):
    def __init__(self, failure_class: str) -> None:
        super().__init__(failure_class)
        self.failure_class = failure_class


class FallbackExhausted(RuntimeError):
    def __init__(self, request_id: str, attempts: Sequence[Mapping[str, Any]]) -> None:
        self.request_id = request_id
        self.attempts = list(attempts)
        tried = ", ".join(f"{item['model_id']} ({item['failure_class']})" for item in attempts)
        super().__init__(f"All configured model attempts were exhausted. Tried: {tried or 'no usable models'}")


class ModelRegistry:
    """SQLite-backed model/config registry. It never stores API key values."""

    def __init__(self, database: Database) -> None:
        self.database = database

    def add_model(self, *, model_id: str, provider: str, model_name: str, base_url: str,
                  api_key_env: str = "", input_cost_per_1k: Decimal | str | float = 0,
                  output_cost_per_1k: Decimal | str | float = 0, strength: int = 1,
                  enabled: bool = True) -> dict[str, Any]:
        if not MODEL_ID_RE.fullmatch(model_id) or not provider.strip() or not model_name.strip():
            raise ModelPolicyError("invalid_model", "model_id, provider and model_name are required and must be valid")
        _validate_endpoint(base_url)
        if api_key_env and not ENV_NAME_RE.fullmatch(api_key_env):
            raise ModelPolicyError("invalid_key_setting", "api_key_env must be an environment variable name")
        in_price, out_price = _price(input_cost_per_1k), _price(output_cost_per_1k)
        if not 1 <= strength <= 5:
            raise ModelPolicyError("invalid_model", "strength must be between 1 and 5")
        now = _now()
        try:
            with self.database.connect() as con:
                con.execute("INSERT INTO llm_models(id,provider,model_name,base_url,api_key_env,input_cost_per_1k,output_cost_per_1k,strength,enabled,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (model_id, provider.strip(), model_name.strip(), base_url.rstrip("/"), api_key_env,
                             str(in_price), str(out_price), strength, int(enabled), now, now))
        except Exception as exc:
            if "UNIQUE" in str(exc).upper():
                raise ModelPolicyError("model_exists", "model id or provider/model name already exists") from exc
            raise
        return self.public_model(self.get_model(model_id))

    def update_model(self, model_id: str, changes: Mapping[str, Any], *, acknowledge_warning: bool = False) -> dict[str, Any]:
        current = self.get_model(model_id)
        allowed = {"provider", "model_name", "base_url", "api_key_env", "input_cost_per_1k", "output_cost_per_1k", "strength", "enabled"}
        if not changes or set(changes) - allowed:
            raise ModelPolicyError("invalid_model", "provide one or more supported model fields")
        values: dict[str, Any] = dict(changes)
        if any(value is None for value in values.values()):
            raise ModelPolicyError("invalid_model", "model update values cannot be null")
        for field in ("provider", "model_name"):
            if field in values and (not isinstance(values[field], str) or not values[field].strip()):
                raise ModelPolicyError("invalid_model", f"{field} must be a non-empty string")
        if "base_url" in values:
            _validate_endpoint(values["base_url"])
            values["base_url"] = values["base_url"].rstrip("/")
        if "api_key_env" in values and values["api_key_env"] and not ENV_NAME_RE.fullmatch(values["api_key_env"]):
            raise ModelPolicyError("invalid_key_setting", "api_key_env must be an environment variable name")
        for name in ("input_cost_per_1k", "output_cost_per_1k"):
            if name in values:
                values[name] = str(_price(values[name]))
        if "strength" in values and not 1 <= int(values["strength"]) <= 5:
            raise ModelPolicyError("invalid_model", "strength must be between 1 and 5")
        if "enabled" in values:
            values["enabled"] = int(bool(values["enabled"]))
            if not values["enabled"] and self._in_use(model_id):
                raise ModelPolicyError("model_in_use", "cannot disable the current default or a configured fallback")
        if self._in_use(model_id):
            env_name = values.get("api_key_env", current["api_key_env"])
            if env_name and not os.environ.get(env_name):
                raise ModelPolicyError("model_unavailable", "cannot change an in-use model to a missing API-key environment variable")
        config = self.config()
        if self._in_use(model_id) and any(field in values for field in ("input_cost_per_1k", "output_cost_per_1k", "strength")):
            baseline = current if model_id == config["default_model_id"] else self.get_model(config["default_model_id"])
            new_price = _price(values.get("input_cost_per_1k", current["input_cost_per_1k"])) + _price(values.get("output_cost_per_1k", current["output_cost_per_1k"]))
            compare_price = _price(baseline["input_cost_per_1k"]) + _price(baseline["output_cost_per_1k"])
            new_strength = int(values.get("strength", current["strength"]))
            cost_jump = new_price > compare_price * Decimal(config["warning_cost_multiplier"]) if compare_price > 0 else new_price > 0
            strength_jump = new_strength - baseline["strength"] >= config["warning_strength_delta"]
            if cost_jump or strength_jump:
                parts = ["notably more expensive"] if cost_jump else []
                if strength_jump:
                    parts.append("notably stronger")
                warning = "Updated default model becomes " + " and ".join(parts) + ". Confirm with acknowledge_warning=true to proceed."
                if not acknowledge_warning:
                    raise ModelPolicyError("default_change_warning", warning, warning=warning)
        values["updated_at"] = _now()
        fields = ",".join(f"{field}=?" for field in values)
        try:
            with self.database.connect() as con:
                con.execute(f"UPDATE llm_models SET {fields} WHERE id=?", (*values.values(), model_id))
        except Exception as exc:
            if "UNIQUE" in str(exc).upper():
                raise ModelPolicyError("model_exists", "provider/model name already exists") from exc
            raise
        return self.public_model(self.get_model(model_id))

    def get_model(self, model_id: str) -> dict[str, Any]:
        with self.database.connect() as con:
            row = con.execute("SELECT * FROM llm_models WHERE id=?", (model_id,)).fetchone()
        if row is None:
            raise ModelPolicyError("model_not_found", f"model {model_id!r} was not found")
        result = dict(row)
        result["enabled"] = bool(result["enabled"])
        result["strength"] = int(result["strength"])
        result["available"] = result["enabled"] and (not result["api_key_env"] or bool(os.environ.get(result["api_key_env"])))
        return result

    def list_models(self) -> list[dict[str, Any]]:
        with self.database.connect() as con:
            ids = [row[0] for row in con.execute("SELECT id FROM llm_models ORDER BY provider,model_name")]
        return [self.public_model(self.get_model(identifier)) for identifier in ids]

    @staticmethod
    def public_model(model: Mapping[str, Any]) -> dict[str, Any]:
        keys = ("id", "provider", "model_name", "base_url", "input_cost_per_1k", "output_cost_per_1k", "strength", "enabled", "available", "created_at", "updated_at")
        result = {key: model[key] for key in keys}
        result["api_key_configured"] = bool(model.get("api_key_env") and os.environ.get(model["api_key_env"]))
        return result

    def providers(self) -> list[dict[str, Any]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for model in self.list_models():
            grouped.setdefault(model["provider"], []).append(model)
        return [{"provider": key, "models": value} for key, value in sorted(grouped.items())]

    def _raw_models(self) -> list[dict[str, Any]]:
        with self.database.connect() as con:
            return [dict(row) for row in con.execute("SELECT * FROM llm_models")]

    def scrub(self, text: str) -> str:
        result = text
        for model in self._raw_models():
            env_name = model.get("api_key_env")
            secret = os.environ.get(env_name, "") if env_name else ""
            if secret and len(secret) >= 4:
                result = result.replace(secret, "[REDACTED]")
        return result

    def config(self) -> dict[str, Any]:
        with self.database.connect() as con:
            row = con.execute("SELECT * FROM llm_gateway_config WHERE singleton_id=1").fetchone()
        result = dict(row)
        for key, public in (("retry_on_json", "retry_on"), ("fallback_on_json", "fallback_on"), ("fallback_order_json", "fallback_order")):
            result[public] = json.loads(result.pop(key))
        result.pop("singleton_id", None)
        return result

    def set_default(self, model_id: str, *, acknowledge_warning: bool = False) -> dict[str, Any]:
        model = self.get_model(model_id)
        if not model["available"]:
            raise ModelPolicyError("model_unavailable", "model is disabled or its configured API key is missing")
        config = self.config()
        old_id = config["default_model_id"]
        warning = None
        if old_id and old_id != model_id:
            old = self.get_model(old_id)
            old_price = _price(old["input_cost_per_1k"]) + _price(old["output_cost_per_1k"])
            new_price = _price(model["input_cost_per_1k"]) + _price(model["output_cost_per_1k"])
            multiplier = Decimal(config["warning_cost_multiplier"])
            cost_jump = new_price > old_price * multiplier if old_price > 0 else new_price > 0
            strength_jump = model["strength"] - old["strength"] >= config["warning_strength_delta"]
            if cost_jump or strength_jump:
                reasons = []
                if cost_jump:
                    reasons.append("notably more expensive")
                if strength_jump:
                    reasons.append("notably stronger")
                warning = "New default is " + " and ".join(reasons) + ". Confirm with acknowledge_warning=true to proceed."
                if not acknowledge_warning:
                    raise ModelPolicyError("default_change_warning", warning, warning=warning)
        with self.database.connect() as con:
            con.execute("UPDATE llm_gateway_config SET default_model_id=?,updated_at=? WHERE singleton_id=1", (model_id, _now()))
        return {"default_model_id": model_id, "warning": warning}

    def update_policy(self, changes: Mapping[str, Any]) -> dict[str, Any]:
        allowed = {"retry_count", "retry_wait_seconds", "retry_on", "fallback_on", "fallback_order", "warning_cost_multiplier", "warning_strength_delta", "acknowledge_warning"}
        if not changes or set(changes) - allowed:
            raise ModelPolicyError("invalid_policy", "unsupported gateway policy field")
        current = self.config()
        values = dict(changes)
        for field in ("retry_on", "fallback_on"):
            if field in values and (not isinstance(values[field], list) or any(item not in FAILURES for item in values[field])):
                raise ModelPolicyError("invalid_policy", f"{field} must contain supported failure classes")
        if "fallback_order" in values:
            order = values["fallback_order"]
            if not isinstance(order, list) or len(set(order)) != len(order):
                raise ModelPolicyError("invalid_policy", "fallback_order must be a unique list of model ids")
            for model_id in order:
                model = self.get_model(model_id)
                if not model["available"]:
                    raise ModelPolicyError("model_unavailable", f"fallback model {model_id!r} is unavailable")
                if model_id == current["default_model_id"]:
                    raise ModelPolicyError("invalid_policy", "default model cannot also be in fallback_order")
            if current["default_model_id"] and not values.get("acknowledge_warning", False):
                baseline = self.get_model(current["default_model_id"])
                baseline_price = _price(baseline["input_cost_per_1k"]) + _price(baseline["output_cost_per_1k"])
                for model_id in order:
                    candidate = self.get_model(model_id)
                    candidate_price = _price(candidate["input_cost_per_1k"]) + _price(candidate["output_cost_per_1k"])
                    expensive = candidate_price > baseline_price * Decimal(current["warning_cost_multiplier"]) if baseline_price > 0 else candidate_price > 0
                    stronger = candidate["strength"] - baseline["strength"] >= current["warning_strength_delta"]
                    if expensive or stronger:
                        why = "more expensive" if expensive else "stronger"
                        raise ModelPolicyError("default_change_warning", f"fallback {model_id!r} is notably {why}; confirm with acknowledge_warning=true")
        if "retry_count" in values and not 0 <= int(values["retry_count"]) <= 5:
            raise ModelPolicyError("invalid_policy", "retry_count must be 0 to 5")
        if "retry_wait_seconds" in values:
            wait = float(values["retry_wait_seconds"])
            if not 0 <= wait <= 60:
                raise ModelPolicyError("invalid_policy", "retry_wait_seconds must be 0 to 60")
            values["retry_wait_seconds"] = str(wait)
        if "warning_cost_multiplier" in values:
            multiplier = _price(values["warning_cost_multiplier"])
            if multiplier < 1 or multiplier > 100:
                raise ModelPolicyError("invalid_policy", "warning_cost_multiplier must be between 1 and 100")
            values["warning_cost_multiplier"] = str(multiplier)
        if "warning_strength_delta" in values and not 1 <= int(values["warning_strength_delta"]) <= 4:
            raise ModelPolicyError("invalid_policy", "warning_strength_delta must be between 1 and 4")
        columns = {"retry_on": "retry_on_json", "fallback_on": "fallback_on_json", "fallback_order": "fallback_order_json"}
        prepared = {}
        for key, value in values.items():
            if key == "acknowledge_warning":
                continue
            column = columns.get(key, key)
            prepared[column] = json.dumps(value) if key in columns else value
        prepared["updated_at"] = _now()
        assignments = ",".join(f"{key}=?" for key in prepared)
        with self.database.connect() as con:
            con.execute(f"UPDATE llm_gateway_config SET {assignments} WHERE singleton_id=1", tuple(prepared.values()))
        return self.config()

    def _in_use(self, model_id: str) -> bool:
        config = self.config()
        return config["default_model_id"] == model_id or model_id in config["fallback_order"]

    def record_attempt(self, *, request_id: str, assistant: str, model: Mapping[str, Any], input_text: str,
                       output_text: str, input_tokens: int, output_tokens: int, status: str,
                       failure_class: str | None) -> dict[str, Any]:
        in_rate = _price(model["input_cost_per_1k"])
        out_rate = _price(model["output_cost_per_1k"])
        cost = (Decimal(input_tokens) * in_rate + Decimal(output_tokens) * out_rate) / Decimal(1000)
        cost = cost.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
        record_id = str(uuid.uuid4())
        with self.database.connect() as con:
            con.execute("INSERT INTO llm_usage_records(id,request_id,assistant,model_id,provider,input_text,output_text,input_tokens,output_tokens,cost_usd,status,failure_class,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (record_id, request_id, assistant, model["id"], model["provider"], input_text, output_text,
                         input_tokens, output_tokens, str(cost), status, failure_class, _now()))
        log.info("llm attempt", extra={"request_id": request_id, "assistant": assistant, "model_id": model["id"],
                                        "provider": model["provider"], "status": status, "input_tokens": input_tokens,
                                        "output_tokens": output_tokens, "cost_usd": str(cost), "failure_class": failure_class})
        return {"input_tokens": input_tokens, "output_tokens": output_tokens, "cost_usd": str(cost)}

    def usage(self, *, limit: int = 100, offset: int = 0, request_id: str | None = None) -> list[dict[str, Any]]:
        with self.database.connect() as con:
            if request_id:
                rows = con.execute("SELECT id,request_id,assistant,model_id,provider,input_text,output_text,input_tokens,output_tokens,cost_usd,status,failure_class,created_at FROM llm_usage_records WHERE request_id=? ORDER BY created_at,id LIMIT ? OFFSET ?", (request_id, limit, offset)).fetchall()
            else:
                rows = con.execute("SELECT id,request_id,assistant,model_id,provider,input_text,output_text,input_tokens,output_tokens,cost_usd,status,failure_class,created_at FROM llm_usage_records ORDER BY created_at DESC,id LIMIT ? OFFSET ?", (limit, offset)).fetchall()
        return [dict(row) for row in rows]

    def usage_total(self) -> dict[str, Any]:
        with self.database.connect() as con:
            rows = con.execute("SELECT cost_usd,input_tokens,output_tokens FROM llm_usage_records").fetchall()
        total = sum((Decimal(row["cost_usd"]) for row in rows), Decimal(0)).quantize(Decimal("0.00000001"))
        return {"calls": len(rows), "cost_usd": str(total), "input_tokens": sum(row["input_tokens"] for row in rows), "output_tokens": sum(row["output_tokens"] for row in rows)}

    def profile(self) -> dict[str, Any]:
        with self.database.connect() as con:
            row = con.execute("SELECT profile_text,updated_at FROM assistant_profiles WHERE profile_id=1").fetchone()
        return dict(row)

    def set_profile(self, profile_text: str) -> dict[str, Any]:
        if len(profile_text) > 20_000:
            raise ModelPolicyError("invalid_profile", "profile text must be at most 20000 characters")
        profile_text = self.scrub(profile_text)
        with self.database.connect() as con:
            con.execute("UPDATE assistant_profiles SET profile_text=?,updated_at=? WHERE profile_id=1", (profile_text, _now()))
        return self.profile()


class LLMGateway:
    """The only provider invocation path; every attempt is metered and persisted."""

    def __init__(self, registry: ModelRegistry, *, provider: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
                 timeout_seconds: float = 45, max_concurrency: int = 2,
                 on_event: Callable[[dict[str, Any]], None] | None = None) -> None:
        if not 1 <= max_concurrency <= 16:
            raise ValueError("LLM concurrency must be between 1 and 16")
        self.registry, self.timeout_seconds = registry, timeout_seconds
        self._provider = provider or self._http_provider
        self._chain = RunnableLambda(lambda _value: None, afunc=self._provider)
        self._limiter = threading.BoundedSemaphore(max_concurrency)
        self.on_event = on_event

    def scrub(self, text: str) -> str:
        return self.registry.scrub(text)

    async def complete(self, messages: Sequence[Mapping[str, Any]], *, assistant: str,
                       model_id: str | None = None, tools: list[dict[str, Any]] | None = None,
                       request_id: str | None = None) -> dict[str, Any]:
        await asyncio.to_thread(self._limiter.acquire)
        request_id = request_id or str(uuid.uuid4())
        if self.on_event:
            self.on_event({"type": "llm.request.started", "request_id": request_id, "assistant": assistant})
        try:
            result = await self._complete(messages, assistant=assistant, model_id=model_id, tools=tools, request_id=request_id)
            if self.on_event:
                self.on_event({"type": "llm.request.completed", "request_id": request_id, "assistant": assistant,
                               "model_id": result["model_id"], "usage": result["usage"]})
            return result
        except Exception as exc:
            if self.on_event:
                event = {"type": "llm.request.failed", "request_id": request_id, "assistant": assistant,
                         "error_type": "fallback_exhausted" if isinstance(exc, FallbackExhausted) else type(exc).__name__}
                if isinstance(exc, FallbackExhausted):
                    event["attempts"] = exc.attempts
                self.on_event(event)
            raise
        finally:
            self._limiter.release()

    async def _complete(self, messages: Sequence[Mapping[str, Any]], *, assistant: str,
                        model_id: str | None = None, tools: list[dict[str, Any]] | None = None,
                        request_id: str | None = None) -> dict[str, Any]:
        request_id = request_id or str(uuid.uuid4())
        config = self.registry.config()
        primary_id = model_id or config["default_model_id"]
        if not primary_id:
            raise ModelPolicyError("default_model_missing", "configure a default model before using assistants")
        primary = self.registry.get_model(primary_id)
        if not primary["available"]:
            raise ModelPolicyError("model_unavailable", f"model {primary_id!r} is disabled or its API key is missing")
        fallback_ids = [item for item in config["fallback_order"] if item != primary_id]
        candidates = [primary_id, *fallback_ids]
        tried: list[dict[str, Any]] = []
        safe_messages = [dict(item) for item in messages]
        for message in safe_messages:
            if isinstance(message.get("content"), str):
                message["content"] = self.scrub(message["content"])
        input_text = "\n".join(str(item.get("content", "")) for item in safe_messages)
        input_tokens_guess = _tokens(input_text)
        for candidate_id in candidates:
            model = self.registry.get_model(candidate_id)
            if not model["available"]:
                self.registry.record_attempt(request_id=request_id, assistant=assistant, model=model,
                    input_text=input_text, output_text="", input_tokens=input_tokens_guess, output_tokens=0,
                    status="failed", failure_class="credentials")
                tried.append({"model_id": candidate_id, "failure_class": "credentials"})
                if "credentials" in config["fallback_on"]:
                    continue
                raise FallbackExhausted(request_id, tried)
            fallback_requested = candidate_id != primary_id
            fallback_allowed = not fallback_requested or (tried and tried[-1]["failure_class"] in config["fallback_on"])
            if not fallback_allowed:
                break
            for retry_index in range(config["retry_count"] + 1):
                try:
                    response = await self._chain.ainvoke({"model": model, "assistant": assistant, "messages": safe_messages, "tools": tools,
                                                          "timeout": self.timeout_seconds})
                    output = self.scrub(str(response.get("text", "")))
                    tool_calls = json.loads(self.scrub(json.dumps(response.get("tool_calls", []), ensure_ascii=False)))
                    if not output and not tool_calls:
                        raise ProviderFailure("invalid_response")
                    usage = response.get("usage") or {}
                    input_tokens = max(0, int(usage.get("input_tokens", input_tokens_guess)))
                    output_tokens = max(0, int(usage.get("output_tokens", _tokens(output))))
                    recorded_output = output or json.dumps(tool_calls, ensure_ascii=False)
                    cost = self.registry.record_attempt(request_id=request_id, assistant=assistant, model=model,
                        input_text=input_text, output_text=recorded_output, input_tokens=input_tokens, output_tokens=output_tokens,
                        status="succeeded", failure_class=None)
                    return {"request_id": request_id, "text": output, "tool_calls": tool_calls,
                            "model_id": candidate_id, "provider": model["provider"], "usage": cost}
                except Exception as exc:
                    failure_class = exc.failure_class if isinstance(exc, ProviderFailure) else _classify(exc)
                    self.registry.record_attempt(request_id=request_id, assistant=assistant, model=model,
                        input_text=input_text, output_text="", input_tokens=input_tokens_guess, output_tokens=0,
                        status="failed", failure_class=failure_class)
                    tried.append({"model_id": candidate_id, "failure_class": failure_class})
                    log.warning("llm provider attempt failed", extra={"request_id": request_id, "model_id": candidate_id,
                                                                      "failure_class": failure_class, "retry_index": retry_index})
                    retry_allowed = failure_class in config["retry_on"] and retry_index < config["retry_count"]
                    if retry_allowed:
                        delay = min(60, float(config["retry_wait_seconds"]) * (2 ** retry_index))
                        if delay:
                            await asyncio.sleep(delay)
                        continue
                    if failure_class not in config["fallback_on"]:
                        raise FallbackExhausted(request_id, tried) from None
                    break
        raise FallbackExhausted(request_id, tried)

    async def _http_provider(self, call: dict[str, Any]) -> dict[str, Any]:
        model = call["model"]
        if model["provider"].casefold() == "anthropic" or "api.anthropic.com" in model["base_url"].casefold():
            return await self._anthropic_provider(call)
        headers = {"content-type": "application/json"}
        if model["api_key_env"]:
            key = os.environ.get(model["api_key_env"])
            if not key:
                raise ProviderFailure("credentials")
            headers["authorization"] = f"Bearer {key}"
        body: dict[str, Any] = {"model": model["model_name"], "messages": call["messages"]}
        if call.get("tools"):
            body["tools"] = call["tools"]
            body["tool_choice"] = "auto"
        try:
            async with httpx.AsyncClient(timeout=call["timeout"], follow_redirects=False) as client:
                response = await client.post(model["base_url"].rstrip("/") + "/chat/completions", json=body, headers=headers)
        except httpx.TimeoutException as exc:
            raise ProviderFailure("timeout") from exc
        except httpx.HTTPError as exc:
            raise ProviderFailure("provider_error") from exc
        if response.status_code == 429:
            raise ProviderFailure("rate_limit")
        if response.status_code < 200 or response.status_code >= 300:
            raise ProviderFailure("provider_error")
        try:
            data = response.json()
            choice = data["choices"][0]["message"]
            content = choice.get("content") or ""
            raw_calls = choice.get("tool_calls") or []
            tool_calls = []
            for item in raw_calls:
                function = item["function"]
                tool_calls.append({"id": str(item.get("id", "")), "name": function["name"], "arguments": json.loads(function.get("arguments", "{}"))})
            usage = data.get("usage") or {}
            return {"text": content, "tool_calls": tool_calls,
                    "usage": {"input_tokens": int(usage.get("prompt_tokens", _tokens(json.dumps(call["messages"])))),
                              "output_tokens": int(usage.get("completion_tokens", _tokens(content)))}}
        except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ProviderFailure("invalid_response") from exc

    async def _anthropic_provider(self, call: dict[str, Any]) -> dict[str, Any]:
        """Translate the gateway's normalized messages/tools to Anthropic Messages API."""
        model = call["model"]
        headers = {"content-type": "application/json", "anthropic-version": "2023-06-01"}
        if model["api_key_env"]:
            key = os.environ.get(model["api_key_env"])
            if not key:
                raise ProviderFailure("credentials")
            headers["x-api-key"] = key
        system_parts = []
        messages = []
        for message in call["messages"]:
            role = message.get("role")
            content = message.get("content") or ""
            if role == "system":
                if content:
                    system_parts.append(str(content))
                continue
            if role == "tool":
                messages.append({"role": "user", "content": [{"type": "tool_result",
                    "tool_use_id": message.get("tool_call_id", ""), "content": str(content)}]})
                continue
            if role not in {"user", "assistant"}:
                continue
            if role == "assistant" and message.get("tool_calls"):
                blocks = []
                if content:
                    blocks.append({"type": "text", "text": str(content)})
                for tool_call in message["tool_calls"]:
                    function = tool_call.get("function", {})
                    try:
                        arguments = json.loads(function.get("arguments", "{}"))
                    except (TypeError, json.JSONDecodeError) as exc:
                        raise ProviderFailure("invalid_response") from exc
                    blocks.append({"type": "tool_use", "id": tool_call.get("id", ""),
                                   "name": function.get("name", ""), "input": arguments})
                content = blocks
            messages.append({"role": role, "content": content})
        body: dict[str, Any] = {"model": model["model_name"], "max_tokens": 4096, "messages": messages}
        if system_parts:
            body["system"] = "\n\n".join(system_parts)
        if call.get("tools"):
            body["tools"] = [{"name": item["function"]["name"],
                              "description": item["function"].get("description", ""),
                              "input_schema": item["function"].get("parameters", {"type": "object", "properties": {}})}
                             for item in call["tools"] if item.get("type") == "function"]
        base = model["base_url"].rstrip("/")
        if base.endswith("/v1"):
            endpoint = base + "/messages"
        elif base.endswith("/messages"):
            endpoint = base
        else:
            endpoint = base + "/v1/messages"
        try:
            async with httpx.AsyncClient(timeout=call["timeout"], follow_redirects=False) as client:
                response = await client.post(endpoint, json=body, headers=headers)
        except httpx.TimeoutException as exc:
            raise ProviderFailure("timeout") from exc
        except httpx.HTTPError as exc:
            raise ProviderFailure("provider_error") from exc
        if response.status_code == 429:
            raise ProviderFailure("rate_limit")
        if response.status_code < 200 or response.status_code >= 300:
            raise ProviderFailure("provider_error")
        try:
            data = response.json()
            blocks = data["content"]
            text = "".join(item.get("text", "") for item in blocks if item.get("type") == "text")
            tool_calls = [{"id": item["id"], "name": item["name"], "arguments": item.get("input", {})}
                          for item in blocks if item.get("type") == "tool_use"]
            usage = data.get("usage") or {}
            return {"text": text, "tool_calls": tool_calls,
                    "usage": {"input_tokens": int(usage.get("input_tokens", _tokens(json.dumps(messages)))),
                              "output_tokens": int(usage.get("output_tokens", _tokens(text)))}}
        except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ProviderFailure("invalid_response") from exc


def _validate_endpoint(value: str) -> None:
    parsed = urlparse(value)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password:
        raise ModelPolicyError("invalid_endpoint", "base_url must be an HTTP(S) endpoint without embedded credentials")
    if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ModelPolicyError("invalid_endpoint", "plain HTTP is allowed only for loopback model servers")


def _price(value: Any) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ModelPolicyError("invalid_price", "model prices must be valid non-negative numbers") from exc
    if not result.is_finite() or result < 0 or result > Decimal("100000"):
        raise ModelPolicyError("invalid_price", "model prices must be finite and between 0 and 100000 per 1K tokens")
    return result


def _tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4) if text else 0


def _classify(error: Exception) -> str:
    if isinstance(error, httpx.TimeoutException) or isinstance(error, TimeoutError):
        return "timeout"
    return "provider_error"


