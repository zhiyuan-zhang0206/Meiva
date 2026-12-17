from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from base.api_contracts.runtime_event import MAX_SEQ, ConfirmedSeq


# meiva:note
# `sdk` survives only as the label of stored publications and turn rows written before the SDK
# delivery mode was retired; configuration refuses it, so no agent runs in it.
class UserDeliveryMode(StrEnum):
    NAIVE = "naive"
    PREFIX = "prefix"
    SDK = "sdk"


RETIRED_SDK_DELIVERY = "the sdk user-delivery mode is retired; use prefix or naive"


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


def _omit_unset_body_state(state: str | None) -> bool:
    return state is None


class UserMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str | None
    suggestions: list[str]
    id: int
    agent_id: int
    mode: UserDeliveryMode
    source_key: str
    created_at: datetime
    seen: bool
    body_state: Literal["temporarily_unavailable"] | None = Field(
        default=None, exclude_if=_omit_unset_body_state
    )


class MarkSeen(BaseModel):
    model_config = ConfigDict(extra="forbid")
    up_to_id: int = Field(ge=1)


class SeenResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seen_id: int
    advanced: bool


class AdvancePublicationSeen(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["advance_seen"]
    up_to_id: int = Field(strict=True, ge=1, le=MAX_SEQ)


class MarkPublicationUnread(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["mark"]


class ClearPublicationUnread(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["clear"]
    observed_revision: ConfirmedSeq


PublicationReadCommand = Annotated[
    AdvancePublicationSeen | MarkPublicationUnread | ClearPublicationUnread,
    Field(discriminator="action"),
]


class PublicationReadResult(BaseModel):
    state: Literal["applied"] = "applied"
    seen_id: int
    manual_unread_revision: ConfirmedSeq | None


class PublicationReadQueued(BaseModel):
    state: Literal["queued"] = "queued"
    operation_key: str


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
