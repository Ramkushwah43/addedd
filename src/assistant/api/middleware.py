"""Request size, rate, and request-observability middleware for the local API."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any


log = logging.getLogger("assistant.api.request")


class RequestControlMiddleware:
    def __init__(
        self,
        app: Any,
        *,
        max_body_bytes: int = 1_000_000,
        rate_limit: int = 120,
        rate_window_seconds: int = 60,
        observer: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes
        self.rate_limit = rate_limit
        self.rate_window_seconds = rate_window_seconds
        if max_body_bytes < 1 or rate_limit < 1 or rate_window_seconds < 1:
            raise ValueError("body and rate limits must be positive")
        self.observer = observer
        self._requests: dict[str, deque[float]] = defaultdict(deque)
        self._lock = asyncio.Lock()

    async def __call__(self, scope: dict[str, Any], receive: Callable[..., Any], send: Callable[..., Any]) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        run_id = f"{stamp}-{uuid.uuid4().hex[:8]}"
        scope.setdefault("state", {})["run_id"] = run_id
        method = scope.get("method", "GET")
        path = scope.get("path", "/")
        client = scope.get("client")
        client_key = client[0] if client else "local-unknown"
        status_code = 500
        headers = dict(scope.get("headers", []))
        raw_length = headers.get(b"content-length")
        if raw_length is not None:
            try:
                if int(raw_length) > self.max_body_bytes:
                    await self._reject(send, 413, "request_too_large", "Request body exceeds the configured limit", run_id)
                    status_code = 413
                    await self._record(run_id, method, path, status_code, started)
                    return
            except ValueError:
                await self._reject(send, 400, "invalid_content_length", "Content-Length is invalid", run_id)
                status_code = 400
                await self._record(run_id, method, path, status_code, started)
                return

        allowed = await self._rate_allowed(client_key)
        if not allowed:
            await self._reject(send, 429, "rate_limited", "Request rate limit exceeded", run_id, [(b"retry-after", str(self.rate_window_seconds).encode())])
            status_code = 429
            await self._record(run_id, method, path, status_code, started)
            return

        chunks = bytearray()
        more = True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                await self._record(run_id, method, path, 499, started)
                return
            if message["type"] != "http.request":
                continue
            chunks.extend(message.get("body", b""))
            if len(chunks) > self.max_body_bytes:
                await self._reject(send, 413, "request_too_large", "Request body exceeds the configured limit", run_id)
                status_code = 413
                await self._record(run_id, method, path, status_code, started)
                return
            more = bool(message.get("more_body", False))

        body = bytes(chunks)
        first = True

        async def replay_receive() -> dict[str, Any]:
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": body, "more_body": False}
            # Once the buffered request body has been replayed, preserve the
            # server's actual disconnect signal for cancellable streams.
            return await receive()

        async def send_with_context(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                extra = [(b"x-run-id", run_id.encode("ascii"))]
                if path.startswith("/v1/"):
                    extra.append((b"x-api-version", b"v1"))
                if path.startswith(("/v1/jobs", "/v1/schedules", "/v1/uploads", "/v1/progress", "/v1/stream")):
                    extra.append((b"cache-control", b"no-store"))
                message = dict(message)
                message["headers"] = list(message.get("headers", [])) + extra
            await send(message)

        try:
            await self.app(scope, replay_receive, send_with_context)
        except Exception:
            status_code = 500
            raise
        finally:
            await self._record(run_id, method, path, status_code, started)

    async def _rate_allowed(self, client: str) -> bool:
        now = time.monotonic()
        async with self._lock:
            bucket = self._requests[client]
            cutoff = now - self.rate_window_seconds
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.rate_limit:
                return False
            bucket.append(now)
            return True

    async def _record(self, run_id: str, method: str, path: str, status: int, started: float) -> None:
        event = {
            "run_id": run_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "method": method,
            "path": path,
            "status": status,
            "duration_ms": round((time.perf_counter() - started) * 1000, 3),
        }
        log.info("api request", extra={"api_event": event})
        if self.observer is not None:
            try:
                self.observer(event)
            except Exception:
                log.warning("request observer callback failed; request response is unaffected")

    async def _reject(
        self,
        send: Callable[..., Any],
        status: int,
        code: str,
        message: str,
        run_id: str,
        extra_headers: list[tuple[bytes, bytes]] | None = None,
    ) -> None:
        payload = json.dumps({"error": {"code": code, "message": message, "request_id": run_id}}).encode("utf-8")
        headers = [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode()), (b"x-run-id", run_id.encode())]
        headers.extend(extra_headers or [])
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": payload})
