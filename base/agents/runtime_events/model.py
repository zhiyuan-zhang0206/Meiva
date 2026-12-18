from __future__ import annotations

import base64
from datetime import datetime
from typing import Annotated, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from base.agents.history.runtime_locators import Digest, Position
from base.api_contracts.runtime_event import (
    Epoch,
    RuntimeEventKind,
    RuntimeProvenance,
    SourceKey,
    truncate_utc_ms,
)


def key_bytes(key: str) -> bytes:
    return base64.urlsafe_b64decode(key + "=")


def wire_key(key: bytes) -> str:
    return base64.urlsafe_b64encode(key).decode("ascii").rstrip("=")


class TurnAnchor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    origin: str
    process_generation: int = Field(ge=0)
    input_keys: tuple[str, ...]
    provider_turn_id: str | None
    record_start: Position | None


class _EventIndex(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    epoch: Epoch
    context_id: UUID
    kind: RuntimeEventKind
    source_key: SourceKey
    semantic_digest: Digest
    provenance: RuntimeProvenance
    visible: bool
    quote_eligible: bool = False
    turn_id: UUID | None = None
    block_id: UUID | None = None
    binding_id: UUID | None = None
    checkpoint_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")
    start_pos: Position | None = None
    end_pos: Position | None = None
    block_pos: Position | None = None
    anchor_digest: Digest | None = None
    fact_ref: Position | None = None
    fact_code: Annotated[int, Field(strict=True, ge=0, le=5)] | None = None
    related_key: SourceKey | None = None
    member_from: Position | None = None
    member_to: Position | None = None
    turn_anchor: TurnAnchor | None = None

    @model_validator(mode="after")
    def _check_turn_anchor_kind(self) -> Self:
        if self.turn_anchor is not None and self.kind is not RuntimeEventKind.TURN_OPENED:
            raise ValueError("Only a turn_opened event can carry a turn anchor")
        return self


class IndexedEvent(_EventIndex):
    started_at: datetime
    ended_at: datetime

    @field_validator("started_at", "ended_at")
    @classmethod
    def _normalize_timestamp(cls, value: datetime) -> datetime:
        return truncate_utc_ms(value)

    @model_validator(mode="after")
    def _check_time_order(self) -> Self:
        if self.ended_at < self.started_at:
            raise ValueError("IndexedEvent ended_at must not precede started_at")
        return self


class UntimedRecoveredEvent(_EventIndex):
    started_at: None = None
    ended_at: None = None


type SealEvent = IndexedEvent | UntimedRecoveredEvent
