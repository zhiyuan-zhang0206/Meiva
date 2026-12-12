from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from base.api_contracts.runtime_event import MAX_SEQ, ConfirmedSeq


class UserDeliveryMode(StrEnum):
    NAIVE = "naive"
    PREFIX = "prefix"
    SDK = "sdk"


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
