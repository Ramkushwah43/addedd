"""M4 async job, schedule, progress-stream, and resumable-upload routes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from assistant.services.jobs import JobError
from assistant.data.repository import ConflictError
from assistant.services.core import InvalidInputError


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class JobRequest(StrictModel):
    kind: Literal["reminder", "daily_briefing"]
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: int = Field(default=0, ge=-100, le=100)
    scheduled_at: str | None = None
    missed_policy: Literal["run_late", "drop", "merge"] = "run_late"
    max_attempts: int = Field(default=5, ge=1, le=20)


class ScheduleRequest(StrictModel):
    kind: Literal["reminder", "daily_briefing"]
    payload: dict[str, Any] = Field(default_factory=dict)
    local_time: str
    timezone: str
    frequency: Literal["daily", "weekly"]
    weekdays: list[int] | None = Field(default=None, min_length=1, max_length=7)
    missed_policy: Literal["run_late", "drop", "merge"] = "run_late"


class UploadRequest(StrictModel):
    workspace: str
    filename: str
    size: int = Field(ge=1, le=50 * 1024 * 1024)


class StreamRequest(StrictModel):
    text: str = Field(min_length=1, max_length=20_000)


def build_router(require_token) -> APIRouter:
    router = APIRouter(prefix="/v1", dependencies=[Depends(require_token)])

    async def execute_once(request: Request, key: str | None, scope: str, payload: dict[str, Any], operation):
        try:
            result, _, _ = await asyncio.to_thread(request.app.state.idempotency.execute, key, scope, payload, operation)
            return result
        except InvalidInputError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ConflictError as exc:
            raise HTTPException(409, str(exc)) from exc

    def safe_upload(session: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in session.items() if key != "temp_path"}

    @router.post("/jobs", status_code=202, tags=["jobs"])
    async def enqueue_job(payload: JobRequest, request: Request, key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
        try:
            body = payload.model_dump()
            return await execute_once(request, key, "POST:/v1/jobs", body,
                                      lambda: (request.app.state.job_queue.enqueue(payload.kind, payload.payload,
                                          priority=payload.priority, scheduled_at=payload.scheduled_at,
                                          missed_policy=payload.missed_policy, max_attempts=payload.max_attempts), 202))
        except JobError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.get("/jobs", tags=["jobs"])
    async def list_jobs(request: Request, limit: int = Query(default=100, ge=1, le=500), offset: int = Query(default=0, ge=0)) -> list[dict[str, Any]]:
        return await asyncio.to_thread(request.app.state.job_queue.list, limit=limit, offset=offset)

    @router.get("/jobs/{job_id}", tags=["jobs"])
    async def get_job(job_id: str, request: Request) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(request.app.state.job_queue.get, job_id)
        except KeyError as exc:
            raise HTTPException(404, "Job not found") from exc

    @router.post("/jobs/{job_id}/cancel", tags=["jobs"])
    async def cancel_job(job_id: str, request: Request, key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
        try:
            return await execute_once(request, key, f"POST:/v1/jobs/{job_id}/cancel", {},
                                      lambda: (request.app.state.job_queue.cancel(job_id), 200))
        except KeyError as exc:
            raise HTTPException(404, "Job not found") from exc

    @router.get("/schedules", tags=["jobs"])
    async def list_schedules(request: Request) -> list[dict[str, Any]]:
        return await asyncio.to_thread(request.app.state.schedule_store.list)

    @router.post("/schedules", status_code=201, tags=["jobs"])
    async def create_schedule(payload: ScheduleRequest, request: Request, key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
        try:
            return await execute_once(request, key, "POST:/v1/schedules", payload.model_dump(),
                                      lambda: (request.app.state.schedule_store.create(payload.kind, payload.payload,
                                          local_time=payload.local_time, timezone_name=payload.timezone,
                                          frequency=payload.frequency, weekdays=payload.weekdays,
                                          missed_policy=payload.missed_policy), 201))
        except JobError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.delete("/schedules/{schedule_id}", tags=["jobs"])
    async def disable_schedule(schedule_id: str, request: Request, key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
        try:
            return await execute_once(request, key, f"DELETE:/v1/schedules/{schedule_id}", {},
                                      lambda: (request.app.state.schedule_store.disable(schedule_id), 200))
        except KeyError as exc:
            raise HTTPException(404, "Schedule not found") from exc

    @router.post("/uploads", status_code=201, tags=["uploads"])
    async def create_upload(payload: UploadRequest, request: Request, key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
        try:
            session = await execute_once(request, key, "POST:/v1/uploads", payload.model_dump(),
                                         lambda: (safe_upload(request.app.state.uploads.create(payload.workspace, payload.filename, payload.size)), 201))
            return safe_upload(session)
        except (JobError, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.put("/uploads/{upload_id}/chunk", tags=["uploads"])
    async def upload_chunk(upload_id: str, request: Request, key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
        content_range = request.headers.get("content-range", "")
        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", content_range)
        if not match:
            raise HTTPException(400, "Content-Range must be bytes start-end/total")
        start, end, total = map(int, match.groups())
        chunk = await request.body()
        if end - start + 1 != len(chunk):
            raise HTTPException(400, "Content-Range does not match the chunk size")
        try:
            session = await execute_once(request, key, f"PUT:/v1/uploads/{upload_id}/chunk", {"content_range": content_range, "sha256": hashlib.sha256(chunk).hexdigest()},
                                         lambda: (safe_upload(request.app.state.uploads.append(upload_id, start, total, chunk)), 200))
            return safe_upload(session)
        except KeyError as exc:
            raise HTTPException(404, "Upload session not found") from exc
        except (JobError, InvalidInputError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/uploads/{upload_id}", tags=["uploads"])
    async def get_upload(upload_id: str, request: Request) -> dict[str, Any]:
        try:
            return safe_upload(await asyncio.to_thread(request.app.state.uploads.get, upload_id))
        except KeyError as exc:
            raise HTTPException(404, "Upload session not found") from exc

    @router.post("/uploads/{upload_id}/finish", status_code=202, tags=["uploads"])
    async def finish_upload(upload_id: str, request: Request, key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
        try:
            result = await execute_once(request, key, f"POST:/v1/uploads/{upload_id}/finish", {},
                                        lambda: (lambda pair: ({"upload": safe_upload(pair[0]), "job": pair[1]}, 202))(request.app.state.uploads.finish(upload_id)))
            return result
        except KeyError as exc:
            raise HTTPException(404, "Upload session not found") from exc
        except JobError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/uploads/{upload_id}/cancel", tags=["uploads"])
    async def cancel_upload(upload_id: str, request: Request, key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
        try:
            result = await execute_once(request, key, f"POST:/v1/uploads/{upload_id}/cancel", {},
                                        lambda: (safe_upload(request.app.state.uploads.cancel(upload_id)), 200))
            return result
        except KeyError as exc:
            raise HTTPException(404, "Upload session not found") from exc

    @router.get("/progress/stream", tags=["jobs"])
    async def progress_stream(request: Request) -> StreamingResponse:
        async def events():
            yield "event: ready\ndata: {}\n\n"
            async for event in request.app.state.progress_feed.subscribe():
                if await request.is_disconnected():
                    break
                yield "event: progress\ndata: " + json.dumps(event, ensure_ascii=False, default=str) + "\n\n"
        return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @router.post("/stream/preview", tags=["jobs"])
    async def stream_preview(payload: StreamRequest, request: Request) -> StreamingResponse:
        async def chunks():
            try:
                for start in range(0, len(payload.text), 32):
                    if await request.is_disconnected():
                        request.app.state.progress_feed.publish({"type": "stream.cancelled"})
                        return
                    part = payload.text[start:start + 32]
                    yield "data: " + json.dumps({"text": part}, ensure_ascii=False) + "\n\n"
                    request.app.state.progress_feed.publish({"type": "stream.chunk", "characters": min(32, len(payload.text) - start)})
                    await asyncio.sleep(0.01)
                yield "event: done\ndata: {}\n\n"
            except asyncio.CancelledError:
                request.app.state.progress_feed.publish({"type": "stream.cancelled"})
                raise
        return StreamingResponse(chunks(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    return router
