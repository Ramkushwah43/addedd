"""M5 model registry, gateway policy, usage, profile, and assistant endpoints."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from assistant.data.repository import NotFoundError
from assistant.services.agents import AssistantRuntime
from assistant.services.llm import FallbackExhausted, ModelPolicyError, ModelRegistry


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModelCreate(StrictModel):
    id: str = Field(min_length=2, max_length=128)
    provider: str = Field(min_length=1, max_length=80)
    model_name: str = Field(min_length=1, max_length=200)
    base_url: str = Field(min_length=8, max_length=500)
    api_key_env: str = ""
    input_cost_per_1k: Decimal = Field(default=Decimal("0"), ge=0)
    output_cost_per_1k: Decimal = Field(default=Decimal("0"), ge=0)
    strength: int = Field(default=1, ge=1, le=5)
    enabled: bool = True


class ModelUpdate(StrictModel):
    provider: str | None = Field(default=None, min_length=1, max_length=80)
    model_name: str | None = Field(default=None, min_length=1, max_length=200)
    base_url: str | None = Field(default=None, min_length=8, max_length=500)
    api_key_env: str | None = None
    input_cost_per_1k: Decimal | None = Field(default=None, ge=0)
    output_cost_per_1k: Decimal | None = Field(default=None, ge=0)
    strength: int | None = Field(default=None, ge=1, le=5)
    enabled: bool | None = None
    acknowledge_warning: bool = False


class DefaultModelRequest(StrictModel):
    model_id: str
    acknowledge_warning: bool = False


class PolicyUpdate(StrictModel):
    retry_count: int | None = Field(default=None, ge=0, le=5)
    retry_wait_seconds: float | None = Field(default=None, ge=0, le=60)
    retry_on: list[str] | None = None
    fallback_on: list[str] | None = None
    fallback_order: list[str] | None = None
    warning_cost_multiplier: Decimal | None = Field(default=None, ge=1, le=100)
    warning_strength_delta: int | None = Field(default=None, ge=1, le=4)
    acknowledge_warning: bool = False


class AssistantChatRequest(StrictModel):
    assistant: Literal["general", "personalized", "calendar", "task"]
    message: str = Field(min_length=1, max_length=20_000)
    conversation_id: str | None = None
    model_id: str | None = None


class ProfileUpdate(StrictModel):
    profile_text: str = Field(max_length=20_000)


def build_router(require_token) -> APIRouter:
    router = APIRouter(prefix="/v1", dependencies=[Depends(require_token)])

    async def run_idempotent(request: Request, key: str | None, scope: str, payload: dict[str, Any], operation):
        try:
            result, _, _ = await asyncio.to_thread(request.app.state.idempotency.execute, key, scope, payload, operation)
            return result
        except Exception as exc:
            if isinstance(exc, ModelPolicyError):
                status = 404 if exc.code == "model_not_found" else 409 if exc.code in {"model_in_use", "default_change_warning"} else 422
                raise HTTPException(status, {"code": exc.code, "message": str(exc), "warning": exc.warning}) from exc
            raise

    @router.get("/models", tags=["models"])
    async def list_models(request: Request) -> list[dict[str, Any]]:
        return await asyncio.to_thread(request.app.state.model_registry.list_models)

    @router.post("/models", status_code=201, tags=["models"])
    async def add_model(payload: ModelCreate, request: Request, key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
        try:
            body = payload.model_dump(mode="json")
            model_id = body["id"]
            model_fields = {name: value for name, value in body.items() if name != "id"}
            return await run_idempotent(request, key, "POST:/v1/models", body,
                                        lambda: (request.app.state.model_registry.add_model(model_id=model_id, **model_fields), 201))
        except ModelPolicyError as exc:
            raise HTTPException(422, {"code": exc.code, "message": str(exc)}) from exc

    @router.put("/models/{model_id}", tags=["models"])
    async def update_model(model_id: str, payload: ModelUpdate, request: Request,
                           key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
        changes = payload.model_dump(exclude_unset=True, mode="json")
        acknowledge = changes.pop("acknowledge_warning", False)
        try:
            return await run_idempotent(request, key, f"PUT:/v1/models/{model_id}", changes | {"acknowledge_warning": acknowledge},
                                        lambda: (request.app.state.model_registry.update_model(model_id, changes, acknowledge_warning=acknowledge), 200))
        except ModelPolicyError as exc:
            raise HTTPException(409 if exc.code in {"model_in_use", "default_change_warning"} else 422,
                                {"code": exc.code, "message": str(exc), "warning": exc.warning}) from exc

    @router.get("/providers", tags=["models"])
    async def list_providers(request: Request) -> list[dict[str, Any]]:
        return await asyncio.to_thread(request.app.state.model_registry.providers)

    @router.get("/gateway/config", tags=["models"])
    async def get_gateway_config(request: Request) -> dict[str, Any]:
        return await asyncio.to_thread(request.app.state.model_registry.config)

    @router.put("/gateway/config", tags=["models"])
    async def update_gateway_config(payload: PolicyUpdate, request: Request,
                                    key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
        changes = payload.model_dump(exclude_unset=True, mode="json")
        try:
            return await run_idempotent(request, key, "PUT:/v1/gateway/config", changes,
                                        lambda: (request.app.state.model_registry.update_policy(changes), 200))
        except ModelPolicyError as exc:
            raise HTTPException(422, {"code": exc.code, "message": str(exc)}) from exc

    @router.get("/gateway/default", tags=["models"])
    async def get_default(request: Request) -> dict[str, Any]:
        config = await asyncio.to_thread(request.app.state.model_registry.config)
        return {"model_id": config["default_model_id"]}

    @router.put("/gateway/default", tags=["models"])
    async def set_default(payload: DefaultModelRequest, request: Request,
                           key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
        body = payload.model_dump()
        try:
            return await run_idempotent(request, key, "PUT:/v1/gateway/default", body,
                                        lambda: (request.app.state.model_registry.set_default(payload.model_id,
                                            acknowledge_warning=payload.acknowledge_warning), 200))
        except ModelPolicyError as exc:
            status = 404 if exc.code == "model_not_found" else 409 if exc.code == "default_change_warning" else 422
            raise HTTPException(status, {"code": exc.code, "message": str(exc), "warning": exc.warning}) from exc

    @router.get("/usage", tags=["models"])
    async def list_usage(request: Request, limit: int = Query(default=100, ge=1, le=500),
                         offset: int = Query(default=0, ge=0), request_id: str | None = None) -> list[dict[str, Any]]:
        return await asyncio.to_thread(request.app.state.model_registry.usage, limit=limit, offset=offset, request_id=request_id)

    @router.get("/usage/total", tags=["models"])
    async def usage_total(request: Request) -> dict[str, Any]:
        return await asyncio.to_thread(request.app.state.model_registry.usage_total)

    @router.get("/assistants", tags=["assistants"])
    async def list_assistants() -> list[dict[str, str]]:
        return [
            {"id": "general", "name": "General chatbot"},
            {"id": "personalized", "name": "Personalized assistant"},
            {"id": "calendar", "name": "Calendar assistant"},
            {"id": "task", "name": "Task assistant"},
        ]

    @router.get("/assistants/profile", tags=["assistants"])
    async def get_profile(request: Request) -> dict[str, Any]:
        return await asyncio.to_thread(request.app.state.model_registry.profile)

    @router.put("/assistants/profile", tags=["assistants"])
    async def set_profile(payload: ProfileUpdate, request: Request,
                          key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
        try:
            body = payload.model_dump()
            return await run_idempotent(request, key, "PUT:/v1/assistants/profile", body,
                                        lambda: (request.app.state.model_registry.set_profile(payload.profile_text), 200))
        except ModelPolicyError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/assistants/chat", tags=["assistants"])
    async def assistant_chat(payload: AssistantChatRequest, request: Request,
                             key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
        body = payload.model_dump()
        def operation():
            result = asyncio.run(request.app.state.assistant_runtime.chat(
                assistant=payload.assistant, message=payload.message, idempotency_key=key or "",
                conversation_id=payload.conversation_id, model_id=payload.model_id))
            return result, 200
        try:
            return await run_idempotent(request, key, "POST:/v1/assistants/chat", body, operation)
        except FallbackExhausted as exc:
            raise HTTPException(503, {"code": "fallback_exhausted", "message": str(exc),
                                      "request_id": exc.request_id, "attempts": exc.attempts}) from exc
        except ModelPolicyError as exc:
            status = 404 if exc.code == "model_not_found" else 409 if exc.code == "model_unavailable" else 422
            raise HTTPException(status, {"code": exc.code, "message": str(exc)}) from exc
        except NotFoundError as exc:
            raise HTTPException(404, "Conversation or referenced record was not found") from exc

    @router.get("/conversations/{conversation_id}", tags=["assistants"])
    async def get_conversation(conversation_id: str, request: Request) -> dict[str, Any]:
        try:
            record = await asyncio.to_thread(request.app.state.repository.get, "conversation", conversation_id)
            messages = await asyncio.to_thread(request.app.state.repository.messages, conversation_id)
            return {"conversation": record, "messages": messages}
        except NotFoundError as exc:
            raise HTTPException(404, "Conversation not found") from exc

    return router
