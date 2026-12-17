from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator


class UserDeliveryMode(StrEnum):
    NAIVE = "naive"
    PREFIX = "prefix"


class PublishMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str | None = Field(max_length=100_000)
    suggestions: list[str] = Field(default_factory=list, max_length=3)

    @field_validator("content")
    @classmethod
    def nonblank_content(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("content must be nonblank; use null to declare no user update")
        return value

    @field_validator("suggestions")
    @classmethod
    def valid_suggestions(cls, values: list[str]) -> list[str]:
        if any(not value.strip() or len(value) > 500 for value in values):
            raise ValueError("suggestions must be nonblank and at most 500 characters")
        if len({value.strip() for value in values}) != len(values):
            raise ValueError("suggestions must be distinct")
        return values

    @model_validator(mode="after")
    def coherent_delivery(self) -> "PublishMessage":
        if self.content is None and self.suggestions:
            raise ValueError("no update requires suggestions=[]")
        return self


StepStatus = Literal["pending", "in_progress", "done", "blocked", "skipped"]

MAX_AGENT_STEPS = 30
MAX_STEP_TITLE_CHARS = 200
MAX_STEP_BLOCKED_REASON_CHARS = 500


class StepItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=MAX_STEP_TITLE_CHARS)
    status: StepStatus
    blocked_reason: str | None = Field(default=None, max_length=MAX_STEP_BLOCKED_REASON_CHARS)

    @field_validator("title")
    @classmethod
    def _clean_title(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("step title must be nonblank")
        return cleaned

    @field_validator("blocked_reason")
    @classmethod
    def _clean_blocked_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(value.split())
        return cleaned or None

    @model_validator(mode="after")
    def _coherent_blocked_reason(self) -> "StepItemIn":
        if self.status == "blocked" and self.blocked_reason is None:
            raise ValueError("blocked steps require a nonblank blocked_reason")
        if self.status != "blocked" and self.blocked_reason is not None:
            raise ValueError("blocked_reason is only allowed when status is 'blocked'")
        return self


class StepItem(StepItemIn):
    status_changed_at: datetime


class SetStepsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    steps: list[StepItemIn] = Field(max_length=MAX_AGENT_STEPS)


class AgentStepsSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    steps: list[StepItem]
    updated_at: datetime | None
    max_visible_items: int = Field(default=6, ge=1, le=MAX_AGENT_STEPS)


_RAW_STEP_LIST: TypeAdapter[list[object]] = TypeAdapter(list[object])
_STEP_ITEMS_IN: TypeAdapter[list[StepItemIn]] = TypeAdapter(list[StepItemIn])


def parse_steps_items(steps: object) -> list[StepItemIn]:
    if not isinstance(steps, list):
        raise TypeError("steps must be a list of dicts")
    raw = _RAW_STEP_LIST.validate_python(steps, strict=True)
    if len(raw) > MAX_AGENT_STEPS:
        raise ValueError(f"steps must contain at most {MAX_AGENT_STEPS} items")
    return _STEP_ITEMS_IN.validate_python(raw)
