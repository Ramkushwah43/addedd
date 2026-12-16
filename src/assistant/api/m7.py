"""M7 durable run, specialist-agent, template, and long-term-memory API."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from assistant.services.core import ConflictError
from assistant.services.m7_runs import AgentRunService, PermanentRunError
from assistant.services.memory import MemoryError, MemoryStore


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MeetingRequest(StrictModel):
    title: str = Field(default="Meeting", min_length=1, max_length=240)
    transcript: str = Field(min_length=1, max_length=200_000)


class PresentationRequest(StrictModel):
    topic: str = Field(min_length=1, max_length=1000)
    workspace: str = Field(min_length=1, max_length=64)
    content: str = Field(default="", max_length=80_000)
    template_id: str | None = Field(default=None, max_length=64)


class EmailDraftRequest(StrictModel):
    recipient: str = Field(default="", max_length=320)
    purpose: str = Field(min_length=1, max_length=1000)
    message: str = Field(min_length=1, max_length=80_000)


class RunOverrides(StrictModel):
    overrides: dict[str, Any] = Field(default_factory=dict)


class MemoryCreate(StrictModel):
    fact_key: str = Field(min_length=1, max_length=120)
    fact_text: str = Field(min_length=1, max_length=2000)
    source_type: str = Field(min_length=1, max_length=80)
    source_id: str = Field(min_length=1, max_length=300)
    excerpt: str = Field(default="", max_length=2000)
    confidence: float = Field(default=0.7, ge=0, le=1)
    expires_at: str | None = None


class MemorySettings(StrictModel):
    auto_capture: bool


class MemoryResolve(StrictModel):
    fact_key: str = Field(min_length=1, max_length=120)
    selected_memory_id: str


class TemplateUpdate(StrictModel):
    name: str = Field(min_length=1, max_length=100)
    parent_id: str | None = Field(default=None, max_length=64)
    style: dict[str, Any] = Field(default_factory=dict)
    version: int | None = Field(default=None, ge=1)


class BrandUpdate(StrictModel):
    rules: dict[str, Any] = Field(default_factory=dict)
    version: int | None = Field(default=None, ge=1)


def build_router(require_token) -> APIRouter:
    router = APIRouter(prefix="/v1", tags=["M7 durable assistants"], dependencies=[Depends(require_token)])

    def runs(request: Request) -> AgentRunService:
        return request.app.state.agent_runs

    def memory(request: Request) -> MemoryStore:
        return request.app.state.memory_store

    def _run_response(run: dict[str, Any]) -> dict[str, Any]:
        return {"id": run["id"], "kind": run["kind"], "status": run["status"], "job_id": run["job_id"],
                "parent_run_id": run["parent_run_id"], "attempts": run["attempts"], "created_at": run["created_at"],
                "status_url": f"/v1/agent-runs/{run['id']}", "events_url": f"/v1/agent-runs/{run['id']}/events"}

    async def _start(request: Request, kind: str, payload: dict[str, Any], key: str | None):
        try:
            run = await asyncio.to_thread(runs(request).start, kind, payload, key or "")
            return _run_response(run)
        except ConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (PermanentRunError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/agent-runs/meetings", status_code=202)
    async def create_meeting_run(payload: MeetingRequest, request: Request,
                                 key: str | None = Header(default=None, alias="Idempotency-Key")):
        return await _start(request, "meeting", payload.model_dump(), key)

    @router.post("/agent-runs/presentations", status_code=202)
    async def create_presentation_run(payload: PresentationRequest, request: Request,
                                      key: str | None = Header(default=None, alias="Idempotency-Key")):
        return await _start(request, "presentation", payload.model_dump(), key)

    @router.post("/agent-runs/email-drafts", status_code=202)
    async def create_email_draft_run(payload: EmailDraftRequest, request: Request,
                                     key: str | None = Header(default=None, alias="Idempotency-Key")):
        return await _start(request, "email", payload.model_dump(), key)

    @router.get("/agent-runs")
    async def list_runs(request: Request, limit: int = Query(default=100, ge=1, le=500),
                        offset: int = Query(default=0, ge=0)):
        result = await asyncio.to_thread(runs(request).list, limit=limit, offset=offset)
        return [_run_response(item) for item in result]

    @router.get("/agent-runs/{run_id}")
    async def get_run(run_id: str, request: Request):
        try:
            return await asyncio.to_thread(runs(request).get, run_id)
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc

    @router.get("/agent-runs/{run_id}/events")
    async def get_run_events(run_id: str, request: Request, after: int = Query(default=0, ge=0)):
        try:
            events = await asyncio.to_thread(runs(request).events, run_id, after=after)
            return {"run_id": run_id, "events": events, "live_stream": "/v1/progress/stream"}
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc

    @router.post("/agent-runs/{run_id}/resume", status_code=202)
    async def resume_run(run_id: str, request: Request,
                         key: str | None = Header(default=None, alias="Idempotency-Key")):
        try:
            return _run_response(await asyncio.to_thread(runs(request).resume, run_id, key or ""))
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc
        except ConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except PermanentRunError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/agent-runs/{run_id}/replay", status_code=202)
    async def replay_run(run_id: str, payload: RunOverrides, request: Request,
                         key: str | None = Header(default=None, alias="Idempotency-Key")):
        try:
            result = await asyncio.to_thread(runs(request).replay, run_id, key or "", payload.overrides)
            return _run_response(result)
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc
        except (PermanentRunError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
        except ConflictError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/agent-runs/{run_id}/branch", status_code=202)
    async def branch_run(run_id: str, payload: RunOverrides, request: Request,
                         key: str | None = Header(default=None, alias="Idempotency-Key")):
        try:
            result = await asyncio.to_thread(runs(request).branch, run_id, key or "", payload.overrides)
            return _run_response(result)
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc
        except (PermanentRunError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
        except ConflictError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/agent-runs/compare")
    async def compare_runs(payload: dict[str, str], request: Request):
        try:
            return await asyncio.to_thread(runs(request).compare, payload["left_run_id"], payload["right_run_id"])
        except KeyError as exc:
            raise HTTPException(404, "Run or compare id not found") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/agent-runs/{run_id}/cancel")
    async def cancel_run(run_id: str, request: Request):
        try:
            return _run_response(await asyncio.to_thread(runs(request).cancel, run_id))
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc
        except ConflictError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/meetings")
    async def meetings(request: Request, limit: int = Query(default=100, ge=1, le=500)):
        return await asyncio.to_thread(runs(request).meetings, limit)

    @router.get("/meetings/commitments")
    async def commitments(request: Request, meeting_id: str | None = None):
        return await asyncio.to_thread(runs(request).commitments, meeting_id)

    @router.post("/meetings/commitments/{commitment_id}/complete")
    async def complete_commitment(commitment_id: str, request: Request):
        try:
            return await asyncio.to_thread(runs(request).close_commitment, commitment_id)
        except KeyError as exc:
            raise HTTPException(404, "Commitment or task not found") from exc
        except ConflictError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/emails/drafts")
    async def email_drafts(request: Request, limit: int = Query(default=100, ge=1, le=500)):
        return await asyncio.to_thread(runs(request).email_drafts, limit)

    @router.get("/presentation/templates")
    async def list_templates(request: Request):
        return await asyncio.to_thread(runs(request).templates)

    @router.put("/presentation/templates/{template_id}")
    async def save_template(template_id: str, payload: TemplateUpdate, request: Request):
        try:
            return await asyncio.to_thread(runs(request).save_template, template_id, payload.name, payload.style,
                                          payload.parent_id, payload.version)
        except KeyError as exc:
            raise HTTPException(404, "Parent template not found") from exc
        except (ValueError, PermanentRunError) as exc:
            raise HTTPException(422, str(exc)) from exc
        except ConflictError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/presentation/brand")
    async def get_brand_rules(request: Request):
        return await asyncio.to_thread(runs(request).brand_rules)

    @router.put("/presentation/brand")
    async def set_brand_rules(payload: BrandUpdate, request: Request):
        try:
            return await asyncio.to_thread(runs(request).set_brand_rules, payload.rules, payload.version)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ConflictError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/memory")
    async def list_memory(request: Request, include_inactive: bool = False,
                          limit: int = Query(default=200, ge=1, le=500)):
        return await asyncio.to_thread(memory(request).list, include_inactive=include_inactive, limit=limit)

    @router.post("/memory", status_code=201)
    async def add_memory(payload: MemoryCreate, request: Request):
        try:
            body = payload.model_dump()
            return await asyncio.to_thread(memory(request).add, **body)
        except MemoryError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.get("/memory/settings")
    async def get_memory_settings(request: Request):
        return await asyncio.to_thread(memory(request).settings)

    @router.put("/memory/settings")
    async def update_memory_settings(payload: MemorySettings, request: Request):
        return await asyncio.to_thread(memory(request).update_settings, payload.auto_capture)

    @router.get("/memory/{memory_id}/why")
    async def why_memory(memory_id: str, request: Request):
        try:
            return await asyncio.to_thread(memory(request).why, memory_id)
        except KeyError as exc:
            raise HTTPException(404, "Memory fact not found") from exc

    @router.post("/memory/resolve")
    async def resolve_memory(payload: MemoryResolve, request: Request):
        try:
            return await asyncio.to_thread(memory(request).resolve, payload.fact_key, payload.selected_memory_id)
        except KeyError as exc:
            raise HTTPException(404, "Conflicting memory fact not found") from exc

    @router.delete("/memory/{memory_id}", status_code=204)
    async def delete_memory(memory_id: str, request: Request):
        if not await asyncio.to_thread(memory(request).delete, memory_id):
            raise HTTPException(404, "Memory fact not found")

    return router
