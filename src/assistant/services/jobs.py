"""SQLite-backed M4 jobs, schedules, a bounded worker, and shared progress feed."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import uuid
from collections.abc import Callable, Mapping
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from assistant.data.database import Database, _now


log = logging.getLogger("assistant.jobs")
POLICIES = {"run_late", "drop", "merge"}


class JobError(ValueError):
    pass


class PersistentJobQueue:
    def __init__(self, database: Database, *, on_event: Callable[[dict[str, Any]], None] | None = None) -> None:
        self.database = database
        self.on_event = on_event

    def _emit(self, event: dict[str, Any]) -> None:
        job = event.get("job") or {}
        safe_event = {key: value for key, value in event.items() if key not in {"job"}}
        if job:
            safe_event["job"] = {key: job.get(key) for key in ("id", "kind", "status", "priority", "attempts", "progress", "updated_at")}
        log.info("job lifecycle", extra={"job_event": safe_event})
        if self.on_event:
            self.on_event(safe_event)

    def enqueue(self, kind: str, payload: Mapping[str, Any], *, priority: int = 0, scheduled_at: str | None = None,
                missed_policy: str = "run_late", max_attempts: int = 5, job_id: str | None = None,
                schedule_id: str | None = None, initial_status: str = "queued", error: str | None = None) -> dict[str, Any]:
        if not kind or len(kind) > 64 or not -100 <= priority <= 100:
            raise JobError("kind and priority are outside allowed bounds")
        if missed_policy not in POLICIES or not 1 <= max_attempts <= 20:
            raise JobError("invalid missed policy or max_attempts")
        now = _now()
        if scheduled_at:
            try:
                due = datetime.fromisoformat(scheduled_at.replace("Z", "+00:00"))
            except ValueError as exc:
                raise JobError("scheduled_at must be an ISO-8601 timestamp") from exc
            if due.tzinfo is None:
                raise JobError("scheduled_at must include a timezone offset")
            due = due.astimezone(timezone.utc)
            scheduled_at = due.isoformat()
            if missed_policy == "drop" and datetime.now(timezone.utc) - due > timedelta(seconds=60):
                initial_status = "dropped"
                error = "Dropped because the one-off job was missed while the application was stopped"
        available = scheduled_at or now
        identifier = job_id or str(uuid.uuid4())
        with self.database.connect() as con:
            con.execute("INSERT INTO background_jobs(id,kind,payload_json,priority,status,max_attempts,available_at,scheduled_at,schedule_id,missed_policy,error,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (identifier, kind, json.dumps(dict(payload), ensure_ascii=False), priority, initial_status, max_attempts, available,
                         scheduled_at, schedule_id, missed_policy, error, now, now))
        result = self.get(identifier)
        self._emit({"type": "job.queued" if initial_status == "queued" else "job.dropped", "job": result})
        return result

    def get(self, job_id: str) -> dict[str, Any]:
        with self.database.connect() as con:
            row = con.execute("SELECT * FROM background_jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        return self._decode(row)

    def list(self, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        with self.database.connect() as con:
            rows = con.execute("SELECT * FROM background_jobs ORDER BY created_at DESC LIMIT ? OFFSET ?", (limit, offset)).fetchall()
        return [self._decode(row) for row in rows]

    def claim(self) -> dict[str, Any] | None:
        now = _now()
        with self.database.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT id FROM background_jobs WHERE status='queued' AND available_at<=? ORDER BY priority DESC,available_at,created_at LIMIT 1", (now,)).fetchone()
            if row is None:
                con.commit()
                return None
            con.execute("UPDATE background_jobs SET status='running',attempts=attempts+1,started_at=?,updated_at=? WHERE id=? AND status='queued'", (now, now, row["id"]))
            con.commit()
        job = self.get(row["id"])
        self._emit({"type": "job.started", "job": job})
        return job

    def progress(self, job_id: str, value: int, message: str | None = None) -> bool:
        value = max(0, min(100, int(value)))
        with self.database.connect() as con:
            row = con.execute("SELECT status,cancel_requested FROM background_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                return True
            if row["cancel_requested"] or row["status"] == "cancelled":
                return False
            con.execute("UPDATE background_jobs SET progress=?,updated_at=? WHERE id=? AND status='running'", (value, _now(), job_id))
        self._emit({"type": "job.progress", "job_id": job_id, "progress": value, "message": message})
        return True

    def complete(self, job_id: str, result: Mapping[str, Any]) -> None:
        now = _now()
        with self.database.connect() as con:
            row = con.execute("SELECT cancel_requested FROM background_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                return
            status = "cancelled" if row["cancel_requested"] else "succeeded"
            con.execute("UPDATE background_jobs SET status=?,progress=?,result_json=?,updated_at=?,finished_at=? WHERE id=?", (status, 100 if status == "succeeded" else 0, json.dumps(dict(result), ensure_ascii=False), now, now, job_id))
        self._emit({"type": f"job.{status}", "job": self.get(job_id)})

    def fail(self, job_id: str, error: str, *, base_delay: float = 2.0, max_delay: float = 3600.0) -> None:
        now_dt = datetime.now(timezone.utc)
        with self.database.connect() as con:
            row = con.execute("SELECT attempts,max_attempts FROM background_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                return
            dead = row["attempts"] >= row["max_attempts"]
            delay = min(max_delay, base_delay * (2 ** max(0, row["attempts"] - 1)))
            available = (now_dt + timedelta(seconds=delay)).isoformat()
            status = "dead" if dead else "queued"
            con.execute("UPDATE background_jobs SET status=?,available_at=?,error=?,updated_at=?,finished_at=? WHERE id=?", (status, available, error[:2000], _now(), _now() if dead else None, job_id))
        self._emit({"type": f"job.{status}", "job": self.get(job_id), "retry_in_seconds": None if dead else delay})

    def cancel(self, job_id: str) -> dict[str, Any]:
        now = _now()
        with self.database.connect() as con:
            row = con.execute("SELECT status FROM background_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            if row["status"] == "queued":
                con.execute("UPDATE background_jobs SET status='cancelled',finished_at=?,updated_at=? WHERE id=?", (now, now, job_id))
            elif row["status"] == "running":
                con.execute("UPDATE background_jobs SET cancel_requested=1,updated_at=? WHERE id=?", (now, job_id))
        job = self.get(job_id)
        self._emit({"type": "job.cancel_requested", "job": job})
        return job

    def is_cancelled(self, job_id: str) -> bool:
        with self.database.connect() as con:
            row = con.execute("SELECT cancel_requested,status FROM background_jobs WHERE id=?", (job_id,)).fetchone()
        return row is None or bool(row["cancel_requested"]) or row["status"] == "cancelled"

    def recover_interrupted(self) -> None:
        now = _now()
        with self.database.connect() as con:
            con.execute("UPDATE background_jobs SET status=CASE WHEN cancel_requested=1 THEN 'cancelled' WHEN attempts>=max_attempts THEN 'dead' ELSE 'queued' END,error='Worker stopped before the job completed',available_at=?,updated_at=?,finished_at=CASE WHEN cancel_requested=1 OR attempts>=max_attempts THEN ? ELSE finished_at END WHERE status='running'", (now, now, now))
        self._emit({"type": "queue.recovered", "timestamp": now})

    @staticmethod
    def _decode(row: Any) -> dict[str, Any]:
        out = dict(row)
        out["payload"] = json.loads(out.pop("payload_json"))
        raw = out.pop("result_json")
        out["result"] = json.loads(raw) if raw else None
        out["cancel_requested"] = bool(out["cancel_requested"])
        return out


class ScheduleStore:
    def __init__(self, database: Database, queue: PersistentJobQueue) -> None:
        self.database, self.queue = database, queue

    def create(self, kind: str, payload: Mapping[str, Any], *, local_time: str, timezone_name: str,
               frequency: str, weekdays: list[int] | None = None, missed_policy: str = "run_late") -> dict[str, Any]:
        if frequency not in {"daily", "weekly"} or missed_policy not in POLICIES:
            raise JobError("frequency must be daily/weekly and missed_policy must be run_late/drop/merge")
        try:
            local = time.fromisoformat(local_time)
            zone = ZoneInfo(timezone_name)
        except Exception as exc:
            raise JobError("local_time or timezone is invalid") from exc
        days = sorted(set(weekdays or []))
        if any(day not in range(7) for day in days) or (frequency == "weekly" and not days):
            raise JobError("weekly schedules require weekdays from 0 (Monday) to 6 (Sunday)")
        if frequency == "daily":
            days = []
        next_run = _next_occurrence(datetime.now(timezone.utc), local, zone, frequency, days)
        schedule_id, now = str(uuid.uuid4()), _now()
        with self.database.connect() as con:
            con.execute("INSERT INTO job_schedules(id,kind,payload_json,local_time,timezone,frequency,weekdays_json,missed_policy,next_run_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (schedule_id, kind, json.dumps(dict(payload), ensure_ascii=False), local.isoformat(timespec="minutes"), timezone_name, frequency, json.dumps(days), missed_policy, next_run.isoformat(), now))
        return self.get(schedule_id)

    def get(self, schedule_id: str) -> dict[str, Any]:
        with self.database.connect() as con:
            row = con.execute("SELECT * FROM job_schedules WHERE id=?", (schedule_id,)).fetchone()
        if row is None:
            raise KeyError(schedule_id)
        result = dict(row)
        result["payload"] = json.loads(result.pop("payload_json"))
        result["weekdays"] = json.loads(result.pop("weekdays_json"))
        result["enabled"] = bool(result["enabled"])
        return result

    def list(self) -> list[dict[str, Any]]:
        with self.database.connect() as con:
            ids = [row[0] for row in con.execute("SELECT id FROM job_schedules ORDER BY created_at DESC")]
        return [self.get(identifier) for identifier in ids]

    def disable(self, schedule_id: str) -> dict[str, Any]:
        with self.database.connect() as con:
            changed = con.execute("UPDATE job_schedules SET enabled=0 WHERE id=?", (schedule_id,)).rowcount
        if not changed:
            raise KeyError(schedule_id)
        return self.get(schedule_id)

    def enqueue_due(self) -> None:
        now = datetime.now(timezone.utc)
        with self.database.connect() as con:
            rows = con.execute("SELECT * FROM job_schedules WHERE enabled=1 AND next_run_at<=?", (now.isoformat(),)).fetchall()
        for row in rows:
            schedule = dict(row)
            local = time.fromisoformat(schedule["local_time"])
            zone = ZoneInfo(schedule["timezone"])
            weekdays = json.loads(schedule["weekdays_json"])
            due = datetime.fromisoformat(schedule["next_run_at"])
            missed_count = 0
            occurrences: list[datetime] = []
            while due <= now and len(occurrences) < 1000:
                missed_count += 1
                if schedule["missed_policy"] != "merge":
                    occurrences.append(due)
                due = _next_occurrence(due, local, zone, schedule["frequency"], weekdays)
            if schedule["missed_policy"] == "merge" and missed_count:
                occurrences = [datetime.fromisoformat(schedule["next_run_at"])]
            for scheduled in occurrences:
                is_missed = (now - scheduled).total_seconds() > 60
                dropped = schedule["missed_policy"] == "drop" and is_missed
                payload = json.loads(schedule["payload_json"])
                if schedule["missed_policy"] == "merge" and missed_count > 1:
                    payload["merged_missed_count"] = missed_count
                self.queue.enqueue(schedule["kind"], payload, scheduled_at=now.isoformat() if dropped else scheduled.isoformat(),
                                   missed_policy=schedule["missed_policy"], schedule_id=schedule["id"],
                                   initial_status="dropped" if dropped else "queued", error="Dropped by missed-job policy" if dropped else None)
            with self.database.connect() as con:
                con.execute("UPDATE job_schedules SET next_run_at=?,last_enqueued_for=? WHERE id=? AND next_run_at=?",
                            (due.isoformat(), now.isoformat(), schedule["id"], schedule["next_run_at"]))


def _next_occurrence(after_utc: datetime, local_clock: time, zone: ZoneInfo, frequency: str, weekdays: list[int]) -> datetime:
    after_utc = after_utc.astimezone(timezone.utc)
    local_after = after_utc.astimezone(zone)
    day = local_after.date()
    for offset in range(0, 15):
        candidate_day = day + timedelta(days=offset)
        if frequency == "weekly" and candidate_day.weekday() not in weekdays:
            continue
        naive = datetime.combine(candidate_day, local_clock)
        candidate = naive.replace(tzinfo=zone, fold=0)
        # Skip local clock values in a daylight-saving gap; next valid day follows.
        if candidate.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != naive:
            continue
        candidate_utc = candidate.astimezone(timezone.utc)
        if candidate_utc > after_utc:
            return candidate_utc
    raise JobError("could not find a valid schedule occurrence")


class ProgressFeed:
    """One fan-out feed shared by background jobs and streaming operations."""
    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        self.subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop

    def publish(self, event: dict[str, Any]) -> None:
        if self.loop and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self._fanout, event)

    def _fanout(self, event: dict[str, Any]) -> None:
        for queue in tuple(self.subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(event)

    async def subscribe(self):
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self.subscribers.add(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            self.subscribers.discard(queue)


class JobWorker:
    def __init__(self, queue: PersistentJobQueue, schedules: ScheduleStore,
                 handlers: Mapping[str, Callable[[dict[str, Any], Callable[[int, str | None], bool]], Mapping[str, Any]]],
                 *, concurrency: int = 2, poll_seconds: float = 0.5) -> None:
        if not 1 <= concurrency <= 16:
            raise ValueError("worker concurrency must be between 1 and 16")
        self.queue, self.schedules, self.handlers = queue, schedules, dict(handlers)
        self.concurrency, self.poll_seconds = concurrency, poll_seconds
        self.active: set[asyncio.Task[Any]] = set()

    async def run(self, stop: asyncio.Event) -> None:
        self.queue.recover_interrupted()
        while not stop.is_set():
            await asyncio.to_thread(self.schedules.enqueue_due)
            self.active = {task for task in self.active if not task.done()}
            if len(self.active) < self.concurrency:
                job = await asyncio.to_thread(self.queue.claim)
                if job:
                    task = asyncio.create_task(self._execute(job), name=f"job-{job['id']}")
                    self.active.add(task)
                    continue
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.poll_seconds)
            except TimeoutError:
                pass
        if self.active:
            await asyncio.gather(*self.active, return_exceptions=True)

    async def _execute(self, job: dict[str, Any]) -> None:
        handler = self.handlers.get(job["kind"])
        if handler is None:
            await asyncio.to_thread(self.queue.fail, job["id"], f"No handler registered for job type {job['kind']}")
            return
        def report(value: int, message: str | None = None) -> bool:
            if self.queue.is_cancelled(job["id"]):
                return False
            return self.queue.progress(job["id"], value, message)
        try:
            result = await asyncio.to_thread(handler, job, report)
            if self.queue.is_cancelled(job["id"]):
                await asyncio.to_thread(self.queue.complete, job["id"], {"cancelled": True})
            else:
                await asyncio.to_thread(self.queue.complete, job["id"], result)
        except Exception as exc:
            log.exception("background job failed", extra={"job_id": job["id"], "kind": job["kind"]})
            await asyncio.to_thread(self.queue.fail, job["id"], f"{type(exc).__name__}: {exc}")
