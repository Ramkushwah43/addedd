"""M3 business rules. No FastAPI or HTTP types are used in this module."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from assistant.data.repository import ConflictError, NotFoundError, Repository


class ServiceError(RuntimeError):
    """Base service error with a stable public code."""

    code = "service_error"


class InvalidInputError(ServiceError):
    code = "invalid_input"


class AccessDeniedError(ServiceError):
    code = "access_denied"


class FileTooLargeError(ServiceError):
    code = "file_too_large"


class FileContentError(ServiceError):
    code = "unsupported_file_content"


class PreconditionError(ServiceError):
    code = "precondition_failed"


class BaseRecordService:
    """CRUD application rules shared by tasks, notes, and events."""

    kind = ""

    def __init__(self, repository: Repository) -> None:
        self.repository = repository

    def list(self, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        return self.repository.list(self.kind, limit=limit, offset=offset)

    def get(self, record_id: str) -> dict[str, Any]:
        return self.repository.get(self.kind, record_id)

    def create(self, payload: Mapping[str, Any], *, record_id: str | None = None) -> dict[str, Any]:
        clean = self.validate(payload, partial=False)
        return self.repository.create(self.kind, clean, record_id=record_id)

    def update(self, record_id: str, changes: Mapping[str, Any], *, expected_version: int) -> dict[str, Any]:
        self.get(record_id)
        clean = self.validate(changes, partial=True)
        if not clean:
            raise InvalidInputError("At least one editable field is required")
        return self.repository.update(self.kind, record_id, clean, expected_version=expected_version)

    def delete(self, record_id: str, *, expected_version: int) -> dict[str, Any]:
        return self.repository.delete(self.kind, record_id, expected_version=expected_version)

    def validate(self, payload: Mapping[str, Any], *, partial: bool) -> dict[str, Any]:
        raise NotImplementedError

    @staticmethod
    def _text(payload: Mapping[str, Any], key: str, *, required: bool, maximum: int) -> str | None:
        value = payload.get(key)
        if value is None and not required:
            return None
        if value == "" and not required:
            return ""
        if not isinstance(value, str) or not value.strip():
            raise InvalidInputError(f"{key} must be a non-empty string")
        value = value.strip()
        if len(value) > maximum:
            raise InvalidInputError(f"{key} must be at most {maximum} characters")
        return value


class TaskService(BaseRecordService):
    kind = "task"
    _fields = {"title", "description", "status", "due_at", "completed_at", "tags"}

    def validate(self, payload: Mapping[str, Any], *, partial: bool) -> dict[str, Any]:
        unknown = set(payload) - self._fields
        if unknown:
            raise InvalidInputError(f"Unsupported task fields: {', '.join(sorted(unknown))}")
        result: dict[str, Any] = {}
        if "title" in payload or not partial:
            result["title"] = self._text(payload, "title", required=True, maximum=240)
        if "description" in payload:
            result["description"] = self._text(payload, "description", required=False, maximum=20_000) or ""
        if "status" in payload:
            status = payload["status"]
            if status not in {"open", "in_progress", "done", "cancelled"}:
                raise InvalidInputError("status must be open, in_progress, done, or cancelled")
            result["status"] = status
        if "due_at" in payload:
            result["due_at"] = _optional_aware_timestamp(payload["due_at"], "due_at")
        if "completed_at" in payload:
            result["completed_at"] = _optional_aware_timestamp(payload["completed_at"], "completed_at")
        if "tags" in payload:
            tags = payload["tags"]
            if not isinstance(tags, list) or len(tags) > 30 or any(not isinstance(tag, str) or len(tag) > 80 for tag in tags):
                raise InvalidInputError("tags must be a list of at most 30 strings of 80 characters or fewer")
            result["tags"] = [tag.strip() for tag in tags if tag.strip()]
        if "status" in result:
            if result["status"] == "done" and not result.get("completed_at"):
                result["completed_at"] = datetime.now(timezone.utc).isoformat()
            elif result["status"] != "done" and not partial:
                result.setdefault("completed_at", None)
        return result


class NoteService(BaseRecordService):
    kind = "note"
    _fields = {"title", "body", "tags"}

    def validate(self, payload: Mapping[str, Any], *, partial: bool) -> dict[str, Any]:
        unknown = set(payload) - self._fields
        if unknown:
            raise InvalidInputError(f"Unsupported note fields: {', '.join(sorted(unknown))}")
        result: dict[str, Any] = {}
        if "title" in payload or not partial:
            result["title"] = self._text(payload, "title", required=True, maximum=240)
        if "body" in payload or not partial:
            result["body"] = self._text(payload, "body", required=True, maximum=200_000)
        if "tags" in payload:
            tags = payload["tags"]
            if not isinstance(tags, list) or len(tags) > 30 or any(not isinstance(tag, str) or len(tag) > 80 for tag in tags):
                raise InvalidInputError("tags must be a list of at most 30 strings of 80 characters or fewer")
            result["tags"] = [tag.strip() for tag in tags if tag.strip()]
        return result


class CalendarService(BaseRecordService):
    kind = "event"
    _fields = {"title", "starts_at", "timezone", "duration_minutes", "recurrence", "exceptions", "location", "notes", "fold"}
    _weekdays = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}

    def update(self, record_id: str, changes: Mapping[str, Any], *, expected_version: int) -> dict[str, Any]:
        current = self.get(record_id)
        merged = {key: value for key, value in current["data"].items() if key in self._fields}
        merged.update(changes)
        clean = self.validate(merged, partial=False)
        return self.repository.update("event", record_id, clean, expected_version=expected_version)

    def validate(self, payload: Mapping[str, Any], *, partial: bool) -> dict[str, Any]:
        unknown = set(payload) - self._fields
        if unknown:
            raise InvalidInputError(f"Unsupported event fields: {', '.join(sorted(unknown))}")
        result: dict[str, Any] = {}
        if "title" in payload or not partial:
            result["title"] = self._text(payload, "title", required=True, maximum=240)
        if "starts_at" in payload or not partial:
            local_start = _naive_datetime(payload.get("starts_at"), "starts_at")
            result["starts_at"] = local_start.isoformat(timespec="seconds")
        if "timezone" in payload or not partial:
            tz_name = payload.get("timezone")
            if not isinstance(tz_name, str) or len(tz_name) > 100:
                raise InvalidInputError("timezone must be a valid IANA timezone name")
            try:
                tz = ZoneInfo(tz_name)
            except ZoneInfoNotFoundError as exc:
                raise InvalidInputError("timezone must be a valid IANA timezone name") from exc
            result["timezone"] = tz_name
        if "duration_minutes" in payload or not partial:
            duration = payload.get("duration_minutes", 30)
            if isinstance(duration, bool) or not isinstance(duration, int) or not 1 <= duration <= 10080:
                raise InvalidInputError("duration_minutes must be between 1 and 10080")
            result["duration_minutes"] = duration
        if "fold" in payload:
            fold = payload["fold"]
            if fold is not None and fold not in (0, 1):
                raise InvalidInputError("fold must be 0 or 1")
            if fold is not None:
                result["fold"] = fold
        if "recurrence" in payload or not partial:
            recurrence = payload.get("recurrence")
            result["recurrence"] = _validate_recurrence(recurrence, self._weekdays)
        if "exceptions" in payload or not partial:
            exceptions = payload.get("exceptions", [])
            if not isinstance(exceptions, list) or len(exceptions) > 500:
                raise InvalidInputError("exceptions must be a list of at most 500 entries")
            normalized: list[dict[str, Any]] = []
            for exc in exceptions:
                if isinstance(exc, str):
                    original = _naive_datetime(exc, "exception")
                    normalized.append({"original_start": original.isoformat(timespec="seconds"), "cancelled": True})
                    continue
                if not isinstance(exc, Mapping):
                    raise InvalidInputError("each exception must be a local datetime or object")
                original = _naive_datetime(exc.get("original_start"), "exception.original_start")
                moved = exc.get("starts_at")
                if exc.get("cancelled") is True:
                    normalized.append({"original_start": original.isoformat(timespec="seconds"), "cancelled": True})
                elif moved is not None:
                    replacement = _naive_datetime(moved, "exception.starts_at")
                    normalized.append({"original_start": original.isoformat(timespec="seconds"), "starts_at": replacement.isoformat(timespec="seconds"), "cancelled": False})
                else:
                    raise InvalidInputError("an event exception must be cancelled or include a replacement starts_at")
            result["exceptions"] = normalized
        for optional in ("location", "notes"):
            if optional in payload:
                result[optional] = self._text(payload, optional, required=False, maximum=2000) or ""
        # Check an explicitly supplied local start for DST gaps. Ambiguous starts
        # use fold=0 unless fold=1 was explicitly supplied.
        if "starts_at" in result and "timezone" in result:
            _resolve_local(datetime.fromisoformat(result["starts_at"]), ZoneInfo(result["timezone"]), int(result.get("fold", 0)))
        return result

    def occurrences(self, start: str, end: str, *, limit: int = 500) -> list[dict[str, Any]]:
        range_start = _aware_datetime(start, "start")
        range_end = _aware_datetime(end, "end")
        if range_end <= range_start:
            raise InvalidInputError("end must be later than start")
        if range_end - range_start > timedelta(days=366):
            raise InvalidInputError("occurrence range cannot exceed 366 days")
        if not 1 <= limit <= 1000:
            raise InvalidInputError("limit must be between 1 and 1000")
        found: list[dict[str, Any]] = []
        for record in self.repository.list("event", limit=1000):
            found.extend(_expand_event(record, range_start, range_end, self._weekdays, limit - len(found)))
            if len(found) >= limit:
                break
        return sorted(found, key=lambda item: item["starts_at"])


class FileService:
    """File operations restricted to explicitly named workspace roots."""

    def __init__(self, workspaces: Mapping[str, str | Path], *, max_file_bytes: int = 1_000_000) -> None:
        if not workspaces:
            raise ValueError("at least one workspace root must be configured")
        if max_file_bytes < 1:
            raise ValueError("max_file_bytes must be positive")
        self.roots: dict[str, Path] = {}
        for name, root in workspaces.items():
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
                raise ValueError("workspace names may contain letters, numbers, underscore, and hyphen")
            path = Path(root).expanduser().resolve(strict=True)
            if not path.is_dir():
                raise ValueError(f"workspace root is not a directory: {name}")
            self.roots[name] = path
        self.max_file_bytes = max_file_bytes

    def list_directory(self, workspace: str, relative_path: str = "") -> list[dict[str, Any]]:
        path = self._resolve(workspace, relative_path, allow_root=True)
        if not path.is_dir():
            raise InvalidInputError("path is not a directory")
        entries = []
        for item in sorted(path.iterdir(), key=lambda child: child.name.casefold()):
            if item.name == ".assistant_uploads":
                continue
            if _is_link(item):
                continue
            resolved = self._resolve(workspace, _relative(self.roots[workspace], item), allow_root=False)
            stat = resolved.stat()
            entries.append({"name": item.name, "type": "directory" if resolved.is_dir() else "file", "size": None if resolved.is_dir() else stat.st_size})
        return entries

    def read(self, workspace: str, relative_path: str) -> dict[str, Any]:
        path = self._resolve(workspace, relative_path, allow_root=False)
        if not path.is_file():
            raise NotFoundError("file was not found")
        if path.stat().st_size > self.max_file_bytes:
            raise FileTooLargeError("file exceeds the configured size limit")
        data = path.read_bytes()
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise FileContentError("only UTF-8 text files can be read through this API") from exc
        return {"path": _relative(self.roots[workspace], path), "content": content, "etag": _etag(data), "size": len(data)}

    def write(self, workspace: str, relative_path: str, content: str, *, if_match: str | None = None) -> dict[str, Any]:
        if not isinstance(content, str):
            raise InvalidInputError("content must be text")
        data = content.encode("utf-8")
        if len(data) > self.max_file_bytes:
            raise FileTooLargeError("file exceeds the configured size limit")
        path = self._resolve(workspace, relative_path, allow_root=False, allow_missing=True)
        if path.exists():
            if not path.is_file():
                raise InvalidInputError("path must name a file")
            current_etag = _etag(path.read_bytes())
            if if_match is None:
                raise PreconditionError("If-Match is required to replace an existing file")
            if if_match != current_etag:
                raise ConflictError("file changed since it was read")
        elif if_match not in (None, "*"):
            raise ConflictError("file does not exist")
        path.parent.mkdir(parents=True, exist_ok=True)
        # Recheck after creating parent directories to avoid following a link that
        # appeared between the first containment check and the write.
        path = self._resolve(workspace, relative_path, allow_root=False, allow_missing=True)
        fd, temp_name = tempfile.mkstemp(prefix=".assistant-", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if _is_link(path):
                raise AccessDeniedError("symbolic links are not allowed in workspace paths")
            os.replace(temp_name, path)
        finally:
            Path(temp_name).unlink(missing_ok=True)
        return {"path": _relative(self.roots[workspace], path), "etag": _etag(data), "size": len(data)}

    def delete(self, workspace: str, relative_path: str, *, if_match: str) -> None:
        path = self._resolve(workspace, relative_path, allow_root=False)
        if not path.is_file():
            raise NotFoundError("file was not found")
        if not if_match:
            raise PreconditionError("If-Match is required to delete a file")
        if _etag(path.read_bytes()) != if_match:
            raise ConflictError("file changed since it was read")
        path.unlink()

    def _resolve(self, workspace: str, relative_path: str, *, allow_root: bool, allow_missing: bool = False) -> Path:
        try:
            root = self.roots[workspace]
        except KeyError:
            # Do not reveal whether similarly named forbidden folders exist.
            raise AccessDeniedError("workspace is not allowed") from None
        if not isinstance(relative_path, str) or "\x00" in relative_path:
            raise AccessDeniedError("path is not allowed")
        normalized = relative_path.replace("\\", "/")
        if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
            raise AccessDeniedError("absolute paths are not allowed")
        parts = [part for part in normalized.split("/") if part not in ("", ".")]
        if ".." in parts:
            raise AccessDeniedError("path traversal is not allowed")
        if parts and parts[0] == ".assistant_uploads":
            raise AccessDeniedError("assistant upload storage is not directly accessible")
        if not parts and not allow_root:
            raise AccessDeniedError("a file path is required")
        candidate = root
        for part in parts:
            candidate = candidate / part
            if _is_link(candidate):
                raise AccessDeniedError("symbolic links are not allowed in workspace paths")
        resolved = candidate.resolve(strict=not allow_missing)
        if not resolved.is_relative_to(root):
            raise AccessDeniedError("path is outside the allowed workspace")
        return resolved


class EventHookDispatcher:
    """Notify user-configured local scripts without accepting commands in requests."""

    def __init__(self, commands: Mapping[str, Sequence[str]] | None = None, *, timeout_seconds: float = 3.0) -> None:
        self.commands = {name: tuple(command) for name, command in (commands or {}).items() if command}
        self.timeout_seconds = timeout_seconds

    def notify(self, event_name: str, payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        results = []
        command = self.commands.get(event_name) or self.commands.get("*")
        if not command:
            return results
        if any(not isinstance(arg, str) or not arg for arg in command):
            raise ValueError("hook commands must be non-empty argument strings")
        try:
            completed = subprocess.run(
                command,
                input=json.dumps(dict(payload), ensure_ascii=False),
                text=True,
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
                shell=False,
                env=_safe_child_environment(),
            )
            results.append({"event": event_name, "returncode": completed.returncode})
        except (OSError, subprocess.TimeoutExpired):
            results.append({"event": event_name, "returncode": None})
        return results


def _optional_aware_timestamp(value: Any, name: str) -> str | None:
    if value is None:
        return None
    return _aware_datetime(value, name).isoformat()


def _naive_datetime(value: Any, name: str) -> datetime:
    if not isinstance(value, str):
        raise InvalidInputError(f"{name} must be an ISO local datetime")
    try:
        result = datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvalidInputError(f"{name} must be an ISO local datetime") from exc
    if result.tzinfo is not None:
        raise InvalidInputError(f"{name} must not include an offset; provide timezone separately")
    return result.replace(microsecond=0)


def _aware_datetime(value: Any, name: str) -> datetime:
    if not isinstance(value, str):
        raise InvalidInputError(f"{name} must be an ISO 8601 datetime with a timezone offset")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvalidInputError(f"{name} must be an ISO 8601 datetime with a timezone offset") from exc
    if result.tzinfo is None:
        raise InvalidInputError(f"{name} must include a timezone offset")
    return result


def _resolve_local(value: datetime, zone: ZoneInfo, fold: int = 0) -> datetime:
    candidate = value.replace(tzinfo=zone, fold=fold)
    round_trip = candidate.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)
    if round_trip != value:
        raise InvalidInputError("local time does not exist because of a daylight-saving clock change")
    return candidate


def _validate_recurrence(value: Any, weekdays: Mapping[str, int]) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise InvalidInputError("recurrence must be an object")
    unknown = set(value) - {"freq", "interval", "byweekday", "until", "count"}
    if unknown:
        raise InvalidInputError(f"unsupported recurrence fields: {', '.join(sorted(unknown))}")
    freq = value.get("freq")
    if freq not in {"daily", "weekly", "monthly"}:
        raise InvalidInputError("recurrence.freq must be daily, weekly, or monthly")
    interval = value.get("interval", 1)
    if isinstance(interval, bool) or not isinstance(interval, int) or not 1 <= interval <= 52:
        raise InvalidInputError("recurrence.interval must be between 1 and 52")
    result: dict[str, Any] = {"freq": freq, "interval": interval}
    days = value.get("byweekday")
    if days is not None:
        if freq != "weekly" or not isinstance(days, list) or not days or any(day not in weekdays for day in days):
            raise InvalidInputError("byweekday is a non-empty list of MO..SU for weekly recurrence")
        result["byweekday"] = sorted(set(days), key=weekdays.__getitem__)
    until = value.get("until")
    if until is not None:
        if not isinstance(until, str):
            raise InvalidInputError("recurrence.until must be an ISO date or local datetime")
        try:
            if len(until) == 10:
                date.fromisoformat(until)
            else:
                _naive_datetime(until, "recurrence.until")
        except ValueError as exc:
            raise InvalidInputError("recurrence.until must be an ISO date or local datetime") from exc
        result["until"] = until
    count = value.get("count")
    if count is not None:
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 1000:
            raise InvalidInputError("recurrence.count must be between 1 and 1000")
        result["count"] = count
    return result


def _expand_event(record: Mapping[str, Any], range_start: datetime, range_end: datetime, weekdays: Mapping[str, int], remaining: int) -> list[dict[str, Any]]:
    if remaining <= 0:
        return []
    data = record["data"]
    zone = ZoneInfo(data["timezone"])
    local_start = datetime.fromisoformat(data["starts_at"])
    duration = timedelta(minutes=int(data.get("duration_minutes", 30)))
    recurrence = data.get("recurrence")
    exceptions = {exc["original_start"]: exc for exc in data.get("exceptions", [])}
    local_begin = range_start.astimezone(zone).date() - timedelta(days=1)
    local_end = range_end.astimezone(zone).date() + timedelta(days=1)
    if not recurrence:
        candidate_days: Sequence[date] = [local_start.date()]
    else:
        candidate_days = []
        day = max(local_start.date(), local_begin)
        candidate: list[date] = []
        accepted_before = 0
        while day <= local_end and len(candidate) < remaining:
            if _recurrence_matches(day, local_start.date(), recurrence, weekdays):
                if recurrence.get("until"):
                    until = recurrence["until"]
                    if day.isoformat() > until[:10]:
                        break
                accepted_before += 1
                # Count semantics count occurrences from the original start; for a
                # bounded query, account for earlier matching dates too.
                if recurrence.get("count"):
                    earlier = _count_recurrences(local_start.date(), day, recurrence, weekdays)
                    if earlier > recurrence["count"]:
                        break
                candidate.append(day)
            day += timedelta(days=1)
        candidate_days = candidate
    out = []
    for occurrence_day in candidate_days:
        original_local = datetime.combine(occurrence_day, local_start.time())
        exception = exceptions.get(original_local.isoformat(timespec="seconds"))
        if exception and exception.get("cancelled", True):
            continue
        actual_local = datetime.fromisoformat(exception["starts_at"]) if exception and exception.get("starts_at") else original_local
        try:
            start = _resolve_local(actual_local, zone, int(data.get("fold", 0)))
        except InvalidInputError:
            # A recurrence landing inside a skipped DST hour is omitted.
            continue
        start_utc = start.astimezone(timezone.utc)
        if range_start.astimezone(timezone.utc) <= start_utc < range_end.astimezone(timezone.utc):
            end = (start_utc + duration).astimezone(zone)
            out.append({
                "event_id": record["id"],
                "title": data["title"],
                "original_start": original_local.isoformat(timespec="seconds"),
                "starts_at": start.isoformat(),
                "ends_at": end.isoformat(),
                "timezone": data["timezone"],
                "version": record["version"],
            })
            if len(out) >= remaining:
                break
    return out


def _recurrence_matches(day: date, start: date, rule: Mapping[str, Any], weekdays: Mapping[str, int]) -> bool:
    interval = rule["interval"]
    delta = (day - start).days
    if day < start:
        return False
    if rule["freq"] == "daily":
        return delta % interval == 0
    if rule["freq"] == "weekly":
        start_week = start - timedelta(days=start.weekday())
        this_week = day - timedelta(days=day.weekday())
        return (this_week - start_week).days // 7 % interval == 0 and day.weekday() in [weekdays[d] for d in rule.get("byweekday", [next(k for k, v in weekdays.items() if v == start.weekday())])]
    months = (day.year - start.year) * 12 + day.month - start.month
    return months >= 0 and months % interval == 0 and day.day == start.day


def _count_recurrences(start: date, end: date, rule: Mapping[str, Any], weekdays: Mapping[str, int]) -> int:
    count = 0
    day = start
    while day <= end:
        if _recurrence_matches(day, start, rule, weekdays):
            count += 1
        day += timedelta(days=1)
    return count


def _etag(data: bytes) -> str:
    return '"' + hashlib.sha256(data).hexdigest() + '"'


def _relative(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def _safe_child_environment() -> dict[str, str]:
    names = ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE")
    return {name: os.environ[name] for name in names if name in os.environ}
