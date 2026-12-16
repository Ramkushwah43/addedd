"""Request schemas for the v1 local API."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TaskCreate(RequestModel):
    title: str = Field(min_length=1, max_length=240)
    description: str = Field(default="", max_length=20_000)
    status: str = "open"
    due_at: str | None = None
    completed_at: str | None = None
    tags: list[str] = Field(default_factory=list, max_length=30)


class TaskPatch(RequestModel):
    title: str | None = Field(default=None, min_length=1, max_length=240)
    description: str | None = Field(default=None, max_length=20_000)
    status: str | None = None
    due_at: str | None = None
    completed_at: str | None = None
    tags: list[str] | None = Field(default=None, max_length=30)


class NoteCreate(RequestModel):
    title: str = Field(min_length=1, max_length=240)
    body: str = Field(min_length=1, max_length=200_000)
    tags: list[str] = Field(default_factory=list, max_length=30)


class NotePatch(RequestModel):
    title: str | None = Field(default=None, min_length=1, max_length=240)
    body: str | None = Field(default=None, min_length=1, max_length=200_000)
    tags: list[str] | None = Field(default=None, max_length=30)


class RecurrenceInput(RequestModel):
    freq: str
    interval: int = Field(default=1, ge=1, le=52)
    byweekday: list[str] | None = Field(default=None, min_length=1, max_length=7)
    until: str | None = None
    count: int | None = Field(default=None, ge=1, le=1000)


class EventException(RequestModel):
    original_start: str
    starts_at: str | None = None
    cancelled: bool = False


class EventCreate(RequestModel):
    title: str = Field(min_length=1, max_length=240)
    starts_at: str
    timezone: str
    duration_minutes: int = Field(default=30, ge=1, le=10_080)
    recurrence: RecurrenceInput | None = None
    exceptions: list[EventException | str] = Field(default_factory=list, max_length=500)
    location: str = Field(default="", max_length=2000)
    notes: str = Field(default="", max_length=2000)
    fold: int | None = Field(default=None, ge=0, le=1)


class EventPatch(RequestModel):
    title: str | None = Field(default=None, min_length=1, max_length=240)
    starts_at: str | None = None
    timezone: str | None = None
    duration_minutes: int | None = Field(default=None, ge=1, le=10_080)
    recurrence: RecurrenceInput | None = None
    exceptions: list[EventException | str] | None = Field(default=None, max_length=500)
    location: str | None = Field(default=None, max_length=2000)
    notes: str | None = Field(default=None, max_length=2000)
    fold: int | None = Field(default=None, ge=0, le=1)


class FileWrite(RequestModel):
    content: str = Field(max_length=1_000_000)


class ErrorBody(BaseModel):
    code: str
    message: str
    request_id: str


class ErrorResponse(BaseModel):
    error: ErrorBody
