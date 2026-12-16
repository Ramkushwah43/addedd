"""FastAPI v1 application for the local desktop assistant."""

from __future__ import annotations

import hmac
import asyncio
import hashlib
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, Security
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.exceptions import HTTPException as StarletteHTTPException

from assistant.data import Database, Repository
from assistant.data.repository import ConflictError, NotFoundError, RepositoryError
from assistant.services import CalendarService, FileService, NoteService, TaskService
from assistant.services.core import (
    AccessDeniedError,
    EventHookDispatcher,
    FileContentError,
    FileTooLargeError,
    InvalidInputError,
    PreconditionError,
    ServiceError,
)
from assistant.services.jobs import JobWorker, PersistentJobQueue, ProgressFeed, ScheduleStore
from assistant.services.uploads import ResumableUploads
from assistant.services.llm import LLMGateway, ModelRegistry
from assistant.services.agents import AssistantRuntime
from assistant.services.knowledge import KnowledgeBase
from assistant.services.memory import MemoryStore
from assistant.services.m7_runs import AgentRunService

from .idempotency import IdempotencyManager
from .middleware import RequestControlMiddleware
from .models import EventCreate, EventPatch, FileWrite, NoteCreate, NotePatch, TaskCreate, TaskPatch


log = logging.getLogger(__name__)
bearer_scheme = HTTPBearer(auto_error=False, scheme_name="LocalApiToken")


def create_app(
    *,
    database_path: str | Path | None = None,
    api_token: str | None = None,
    workspaces: Mapping[str, str | Path] | None = None,
    hook_commands: Mapping[str, Sequence[str]] | None = None,
    request_observer: Callable[[dict[str, Any]], None] | None = None,
    max_body_bytes: int = 1_000_000,
    rate_limit: int = 120,
    rate_window_seconds: int = 60,
    llm_provider: Callable[[dict[str, Any]], Any] | None = None,
) -> FastAPI:
    """Create the local API. Token and workspace roots must be user configured."""
    token = api_token if api_token is not None else os.environ.get("ASSISTANT_API_TOKEN")
    if not token or len(token) < 16:
        raise RuntimeError("Set ASSISTANT_API_TOKEN to a random token of at least 16 characters")
    configured_workspaces = dict(workspaces) if workspaces is not None else _workspaces_from_environment()
    if not configured_workspaces:
        raise RuntimeError("Set ASSISTANT_WORKSPACES to a JSON object of allowed workspace names and paths")
    configured_database = Path(database_path) if database_path is not None else _database_path_from_environment()

    database = Database(configured_database)
    repository = Repository(database)  # upgrades the Alembic schema to the current head
    tasks = TaskService(repository)
    notes = NoteService(repository)
    calendar = CalendarService(repository)
    files = FileService(configured_workspaces, max_file_bytes=max_body_bytes)
    hooks = EventHookDispatcher(hook_commands if hook_commands is not None else _hooks_from_environment())
    idempotency = IdempotencyManager(database)
    progress_feed = ProgressFeed()
    job_queue = PersistentJobQueue(database, on_event=progress_feed.publish)
    schedule_store = ScheduleStore(database, job_queue)
    uploads = ResumableUploads(database, configured_workspaces, job_queue)
    knowledge_base = KnowledgeBase(database)
    memory_store = MemoryStore(database)
    model_registry = ModelRegistry(database)
    llm_gateway = LLMGateway(model_registry, provider=llm_provider,
                             timeout_seconds=float(os.environ.get("ASSISTANT_LLM_TIMEOUT_SECONDS", "45")),
                             max_concurrency=int(os.environ.get("ASSISTANT_JOB_CONCURRENCY", "2")),
                             on_event=progress_feed.publish)
    assistant_runtime = AssistantRuntime(llm_gateway, model_registry, repository, tasks, calendar, knowledge_base, memory_store)
    agent_runs = AgentRunService(database, job_queue, progress_feed, llm_gateway, tasks, files, knowledge_base, configured_workspaces)

    def handle_notification(job: dict[str, Any], report: Callable[[int, str | None], bool]) -> Mapping[str, Any]:
        if not report(50, "Reminder is due"):
            return {"cancelled": True}
        event_type = "reminder.due" if job["kind"] == "reminder" else "daily_briefing.ready"
        progress_feed.publish({"type": event_type, "job_id": job["id"], "payload": job["payload"]})
        return {"notified": True, "payload": job["payload"]}

    def handle_import(job: dict[str, Any], report: Callable[[int, str | None], bool]) -> Mapping[str, Any]:
        payload = job["payload"]
        root = uploads.root(payload["workspace"])
        raw_source = root / payload["path"]
        if raw_source.is_symlink():
            raise ValueError("symbolic links cannot be imported")
        source = raw_source.resolve(strict=True)
        if not source.is_relative_to(root) or source.stat().st_size > 50 * 1024 * 1024:
            raise ValueError("import path is outside the allowed workspace or exceeds 50 MiB")
        raw_content = source.read_bytes()
        if hashlib.sha256(raw_content).hexdigest() != payload["sha256"]:
            raise ValueError("uploaded content changed after validation")
        text = raw_content.decode("utf-8-sig")
        if not text.strip():
            raise ValueError("uploaded document is empty")
        chunks = [text[index:index + 180_000] for index in range(0, len(text), 180_000)]
        created = 0
        for index, chunk in enumerate(chunks, 1):
            if not report(int((index - 1) * 100 / len(chunks)), f"Importing section {index} of {len(chunks)}"):
                return {"cancelled": True, "sections_imported": created}
            notes.create({"title": f"{payload['filename']} (part {index})", "body": chunk, "tags": ["imported", Path(payload['filename']).suffix.lstrip(".").lower()]})
            created += 1
        report(100, "Import complete")
        knowledge_base.ingest_text(
            f"upload:{payload['workspace']}:{payload['path']}", payload["filename"], text,
            content_type={".md": "text/markdown", ".csv": "text/csv", ".json": "application/json",
                          ".jsonl": "application/x-ndjson"}.get(Path(payload["filename"]).suffix.lower(), "text/plain"),
            metadata={"workspace": payload["workspace"], "sha256": payload["sha256"]},
        )
        uploads.mark_imported(payload["upload_id"])
        return {"filename": payload["filename"], "notes_created": created, "knowledge_indexed": True,
                "sha256": payload["sha256"]}

    worker = JobWorker(job_queue, schedule_store,
                       {"reminder": handle_notification, "daily_briefing": handle_notification, "document_import": handle_import,
                        "agent_run": agent_runs.handle_job},
                       concurrency=int(os.environ.get("ASSISTANT_JOB_CONCURRENCY", "2")))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        progress_feed.bind(asyncio.get_running_loop())
        stop_worker = asyncio.Event()
        worker_task = asyncio.create_task(worker.run(stop_worker), name="assistant-job-worker")
        yield
        stop_worker.set()
        await worker_task

    app = FastAPI(
        title="Local Desktop Assistant API",
        description="Loopback-only, single-token API for local tasks, notes, calendar, and allowed workspace files.",
        version="1.0.0",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )
    app.state.database = database
    app.state.repository = repository
    app.state.services = {"tasks": tasks, "notes": notes, "calendar": calendar, "files": files}
    app.state.idempotency = idempotency
    app.state.hooks = hooks
    app.state.job_queue = job_queue
    app.state.schedule_store = schedule_store
    app.state.uploads = uploads
    app.state.progress_feed = progress_feed
    app.state.job_worker = worker
    app.state.model_registry = model_registry
    app.state.llm_gateway = llm_gateway
    app.state.assistant_runtime = assistant_runtime
    app.state.knowledge_base = knowledge_base
    app.state.memory_store = memory_store
    app.state.agent_runs = agent_runs
    app.add_middleware(
        RequestControlMiddleware,
        max_body_bytes=max_body_bytes,
        rate_limit=rate_limit,
        rate_window_seconds=rate_window_seconds,
        observer=request_observer,
    )

    def require_token(
        credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
    ) -> None:
        if credentials is None or credentials.scheme.lower() != "bearer" or not hmac.compare_digest(credentials.credentials, token):
            raise HTTPException(status_code=401, detail="A valid local API token is required", headers={"WWW-Authenticate": "Bearer"})

    from .m4 import build_router
    from .m5 import build_router as build_m5_router
    from .m6 import build_router as build_m6_router
    from .m7 import build_router as build_m7_router
    app.include_router(build_router(require_token))
    app.include_router(build_m5_router(require_token))
    app.include_router(build_m6_router(require_token))
    app.include_router(build_m7_router(require_token))

    @app.exception_handler(ServiceError)
    async def service_error_handler(request: Request, exc: ServiceError) -> JSONResponse:
        status = {
            "invalid_input": 422,
            "access_denied": 403,
            "file_too_large": 413,
            "unsupported_file_content": 415,
            "precondition_failed": 428,
        }.get(exc.code, 400)
        return _error(status, exc.code, str(exc), _run_id(request))

    @app.exception_handler(NotFoundError)
    async def not_found_handler(request: Request, exc: NotFoundError) -> JSONResponse:
        return _error(404, "not_found", "The requested resource was not found", _run_id(request))

    @app.exception_handler(ConflictError)
    async def conflict_handler(request: Request, exc: ConflictError) -> JSONResponse:
        return _error(409, "conflict", str(exc), _run_id(request))

    @app.exception_handler(RepositoryError)
    async def repository_error_handler(request: Request, exc: RepositoryError) -> JSONResponse:
        return _error(409, "data_conflict", "The operation conflicts with current data", _run_id(request))

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        fields = [".".join(str(part) for part in err.get("loc", ())) for err in exc.errors()]
        message = "Request validation failed" + (f" for: {', '.join(fields[:8])}" if fields else "")
        return _error(422, "validation_error", message, _run_id(request))

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        message_by_status = {404: "The requested resource was not found", 405: "Method is not allowed", 401: "A valid local API token is required"}
        return _error(exc.status_code, "http_error", message_by_status.get(exc.status_code, "Request could not be completed"), _run_id(request), headers=exc.headers)

    @app.exception_handler(Exception)
    async def unexpected_error_handler(request: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled local API error", extra={"run_id": _run_id(request), "path": request.url.path})
        return _error(500, "internal_error", "The request could not be completed", _run_id(request))

    @app.get("/healthz", tags=["system"])
    def health() -> dict[str, str]:
        return {"status": "ok", "api_version": "v1"}

    @app.get("/v1/tasks", tags=["tasks"], dependencies=[Depends(require_token)])
    def list_tasks(limit: int = Query(default=100, ge=1, le=1000), offset: int = Query(default=0, ge=0)) -> list[dict[str, Any]]:
        return tasks.list(limit=limit, offset=offset)

    @app.post("/v1/tasks", tags=["tasks"], status_code=201, dependencies=[Depends(require_token)])
    def create_task(payload: TaskCreate, key: str | None = Header(default=None, alias="Idempotency-Key")) -> JSONResponse:
        data = payload.model_dump()
        scope = f"POST:/v1/tasks"

        def operation() -> tuple[dict[str, Any], int]:
            if key is None:
                raise InvalidInputError("Idempotency-Key is required")
            record_id = idempotency.resource_id(key, scope)
            try:
                result = tasks.create(data, record_id=record_id)
            except ConflictError:
                result = tasks.get(record_id)
            _notify(hooks, "task.created", result)
            return result, 201

        result, status, _ = idempotency.execute(key, scope, data, operation)
        return _record_response(result, status)

    @app.get("/v1/tasks/{record_id}", tags=["tasks"], dependencies=[Depends(require_token)])
    def get_task(record_id: str, response: Response) -> dict[str, Any]:
        result = tasks.get(record_id)
        response.headers["ETag"] = _etag(result["version"])
        return result

    @app.patch("/v1/tasks/{record_id}", tags=["tasks"], dependencies=[Depends(require_token)])
    def update_task(
        record_id: str,
        payload: TaskPatch,
        if_match: str | None = Header(default=None, alias="If-Match"),
        key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        expected = _expected_version(if_match)
        changes = payload.model_dump(exclude_unset=True)
        scope = f"PATCH:/v1/tasks/{record_id}"

        def operation() -> tuple[dict[str, Any], int]:
            result = tasks.update(record_id, changes, expected_version=expected)
            _notify(hooks, "task.updated", result)
            return result, 200

        result, status, _ = idempotency.execute(
            key,
            scope,
            {"if_match": if_match, "changes": changes},
            operation,
        )
        return _record_response(result, status)

    @app.delete("/v1/tasks/{record_id}", tags=["tasks"], dependencies=[Depends(require_token)])
    def delete_task(
        record_id: str,
        if_match: str | None = Header(default=None, alias="If-Match"),
        key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        expected = _expected_version(if_match)
        scope = f"DELETE:/v1/tasks/{record_id}"

        def operation() -> tuple[dict[str, Any], int]:
            result = tasks.delete(record_id, expected_version=expected)
            _notify(hooks, "task.deleted", result)
            return result, 200

        result, status, _ = idempotency.execute(
            key,
            scope,
            {"if_match": if_match},
            operation,
        )
        return _record_response(result, status)

    @app.get("/v1/notes", tags=["notes"], dependencies=[Depends(require_token)])
    def list_notes(limit: int = Query(default=100, ge=1, le=1000), offset: int = Query(default=0, ge=0)) -> list[dict[str, Any]]:
        return notes.list(limit=limit, offset=offset)

    @app.post("/v1/notes", tags=["notes"], status_code=201, dependencies=[Depends(require_token)])
    def create_note(payload: NoteCreate, key: str | None = Header(default=None, alias="Idempotency-Key")) -> JSONResponse:
        data = payload.model_dump()
        scope = "POST:/v1/notes"

        def operation() -> tuple[dict[str, Any], int]:
            if key is None:
                raise InvalidInputError("Idempotency-Key is required")
            record_id = idempotency.resource_id(key, scope)
            try:
                result = notes.create(data, record_id=record_id)
            except ConflictError:
                result = notes.get(record_id)
            return result, 201

        result, status, _ = idempotency.execute(key, scope, data, operation)
        return _record_response(result, status)

    @app.get("/v1/notes/{record_id}", tags=["notes"], dependencies=[Depends(require_token)])
    def get_note(record_id: str, response: Response) -> dict[str, Any]:
        result = notes.get(record_id)
        response.headers["ETag"] = _etag(result["version"])
        return result

    @app.patch("/v1/notes/{record_id}", tags=["notes"], dependencies=[Depends(require_token)])
    def update_note(
        record_id: str,
        payload: NotePatch,
        if_match: str | None = Header(default=None, alias="If-Match"),
        key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        expected = _expected_version(if_match)
        changes = payload.model_dump(exclude_unset=True)
        scope = f"PATCH:/v1/notes/{record_id}"
        result, status, _ = idempotency.execute(key, scope, {"if_match": if_match, "changes": changes}, lambda: (notes.update(record_id, changes, expected_version=expected), 200))
        return _record_response(result, status)

    @app.delete("/v1/notes/{record_id}", tags=["notes"], dependencies=[Depends(require_token)])
    def delete_note(
        record_id: str,
        if_match: str | None = Header(default=None, alias="If-Match"),
        key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        expected = _expected_version(if_match)
        scope = f"DELETE:/v1/notes/{record_id}"
        result, status, _ = idempotency.execute(key, scope, {"if_match": if_match}, lambda: (notes.delete(record_id, expected_version=expected), 200))
        return _record_response(result, status)

    @app.get("/v1/events", tags=["calendar"], dependencies=[Depends(require_token)])
    def list_events(limit: int = Query(default=100, ge=1, le=1000), offset: int = Query(default=0, ge=0)) -> list[dict[str, Any]]:
        return calendar.list(limit=limit, offset=offset)

    @app.get("/v1/events/occurrences", tags=["calendar"], dependencies=[Depends(require_token)])
    def event_occurrences(
        start: str = Query(description="ISO 8601 range start with timezone offset"),
        end: str = Query(description="ISO 8601 range end with timezone offset"),
        limit: int = Query(default=500, ge=1, le=1000),
    ) -> list[dict[str, Any]]:
        return calendar.occurrences(start, end, limit=limit)

    @app.post("/v1/events", tags=["calendar"], status_code=201, dependencies=[Depends(require_token)])
    def create_event(payload: EventCreate, key: str | None = Header(default=None, alias="Idempotency-Key")) -> JSONResponse:
        data = payload.model_dump(mode="json")
        scope = "POST:/v1/events"

        def operation() -> tuple[dict[str, Any], int]:
            if key is None:
                raise InvalidInputError("Idempotency-Key is required")
            record_id = idempotency.resource_id(key, scope)
            try:
                result = calendar.create(data, record_id=record_id)
            except ConflictError:
                result = calendar.get(record_id)
            _notify(hooks, "event.created", result)
            return result, 201

        result, status, _ = idempotency.execute(key, scope, data, operation)
        return _record_response(result, status)

    @app.get("/v1/events/{record_id}", tags=["calendar"], dependencies=[Depends(require_token)])
    def get_event(record_id: str, response: Response) -> dict[str, Any]:
        result = calendar.get(record_id)
        response.headers["ETag"] = _etag(result["version"])
        return result

    @app.patch("/v1/events/{record_id}", tags=["calendar"], dependencies=[Depends(require_token)])
    def update_event(
        record_id: str,
        payload: EventPatch,
        if_match: str | None = Header(default=None, alias="If-Match"),
        key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        expected = _expected_version(if_match)
        changes = payload.model_dump(exclude_unset=True, mode="json")
        scope = f"PATCH:/v1/events/{record_id}"

        def operation() -> tuple[dict[str, Any], int]:
            result = calendar.update(record_id, changes, expected_version=expected)
            _notify(hooks, "event.updated", result)
            return result, 200

        result, status, _ = idempotency.execute(key, scope, {"if_match": if_match, "changes": changes}, operation)
        return _record_response(result, status)

    @app.delete("/v1/events/{record_id}", tags=["calendar"], dependencies=[Depends(require_token)])
    def delete_event(
        record_id: str,
        if_match: str | None = Header(default=None, alias="If-Match"),
        key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        expected = _expected_version(if_match)
        scope = f"DELETE:/v1/events/{record_id}"

        def operation() -> tuple[dict[str, Any], int]:
            result = calendar.delete(record_id, expected_version=expected)
            _notify(hooks, "event.deleted", result)
            return result, 200

        result, status, _ = idempotency.execute(key, scope, {"if_match": if_match}, operation)
        return _record_response(result, status)

    @app.get("/v1/files/{workspace}/list", tags=["files"], dependencies=[Depends(require_token)])
    def list_files(workspace: str, path: str = Query(default="")) -> list[dict[str, Any]]:
        return files.list_directory(workspace, path)

    @app.get("/v1/files/{workspace}/content", tags=["files"], dependencies=[Depends(require_token)])
    def read_file(workspace: str, response: Response, path: str = Query(...)) -> dict[str, Any]:
        result = files.read(workspace, path)
        response.headers["ETag"] = result["etag"]
        return result

    @app.put("/v1/files/{workspace}/content", tags=["files"], dependencies=[Depends(require_token)])
    def write_file(
        workspace: str,
        payload: FileWrite,
        path: str = Query(...),
        if_match: str | None = Header(default=None, alias="If-Match"),
        key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        content = payload.content
        scope = f"PUT:/v1/files/{workspace}/content?path={path}"
        result, status, _ = idempotency.execute(
            key,
            scope,
            {"if_match": if_match, "content": content},
            lambda: (files.write(workspace, path, content, if_match=if_match), 200),
        )
        return JSONResponse(jsonable_encoder(result), status_code=status, headers={"ETag": result["etag"]})

    @app.delete("/v1/files/{workspace}/content", tags=["files"], dependencies=[Depends(require_token)])
    def delete_file(
        workspace: str,
        path: str = Query(...),
        if_match: str | None = Header(default=None, alias="If-Match"),
        key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        if not if_match:
            raise PreconditionError("If-Match is required to delete a file")
        scope = f"DELETE:/v1/files/{workspace}/content?path={path}"
        result, status, _ = idempotency.execute(
            key,
            scope,
            {"if_match": if_match},
            lambda: (_delete_file(files, workspace, path, if_match), 200),
        )
        return JSONResponse(jsonable_encoder(result), status_code=status)

    return app


def _delete_file(files: FileService, workspace: str, path: str, if_match: str) -> dict[str, Any]:
    files.delete(workspace, path, if_match=if_match)
    return {"deleted": True, "workspace": workspace, "path": path}


def _expected_version(if_match: str | None) -> int:
    if if_match is None:
        raise PreconditionError("If-Match is required for updates and deletes")
    match = re.fullmatch(r'"([1-9][0-9]*)"', if_match.strip())
    if not match:
        raise PreconditionError("If-Match must contain the record ETag returned by a GET request")
    return int(match.group(1))


def _etag(version: int) -> str:
    return f'"{version}"'


def _record_response(result: dict[str, Any], status: int) -> JSONResponse:
    headers = {"ETag": _etag(result["version"])} if isinstance(result.get("version"), int) else {}
    return JSONResponse(jsonable_encoder(result), status_code=status, headers=headers)


def _notify(hooks: EventHookDispatcher, event_name: str, record: Mapping[str, Any]) -> None:
    payload = {"kind": record.get("kind"), "id": record.get("id"), "version": record.get("version"), "action": event_name.rsplit(".", 1)[-1]}
    for result in hooks.notify(event_name, payload):
        if result["returncode"] != 0:
            log.warning("local event hook failed", extra={"event": event_name, "returncode": result["returncode"]})


def _error(status: int, code: str, message: str, request_id: str, *, headers: Mapping[str, str] | None = None) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message, "request_id": request_id}},
        status_code=status,
        headers=dict(headers or {}),
    )


def _run_id(request: Request) -> str:
    return str(getattr(request.state, "run_id", "unknown"))


def _database_path_from_environment() -> Path:
    explicit = os.environ.get("ASSISTANT_DB_PATH")
    if explicit:
        return Path(explicit).expanduser()
    data_root = Path(os.environ.get("ASSISTANT_DATA_DIR", "~/.desktop-assistant")).expanduser()
    return data_root / "db" / "assistant.sqlite3"


def _workspaces_from_environment() -> dict[str, Path]:
    raw = os.environ.get("ASSISTANT_WORKSPACES", "")
    if not raw:
        return {}
    try:
        values = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("ASSISTANT_WORKSPACES must be a JSON object of names to paths") from exc
    if not isinstance(values, dict) or any(not isinstance(name, str) or not isinstance(path, str) for name, path in values.items()):
        raise RuntimeError("ASSISTANT_WORKSPACES must be a JSON object of names to paths")
    return {name: Path(path).expanduser() for name, path in values.items()}


def _hooks_from_environment() -> dict[str, Sequence[str]]:
    raw = os.environ.get("ASSISTANT_EVENT_HOOKS", "")
    if not raw:
        return {}
    try:
        values = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("ASSISTANT_EVENT_HOOKS must be a JSON object of event names to command arrays") from exc
    if not isinstance(values, dict) or any(
        not isinstance(name, str)
        or not name
        or not isinstance(command, list)
        or not command
        or any(not isinstance(arg, str) or not arg for arg in command)
        for name, command in values.items()
    ):
        raise RuntimeError("ASSISTANT_EVENT_HOOKS must be a JSON object of event names to command arrays")
    return values
