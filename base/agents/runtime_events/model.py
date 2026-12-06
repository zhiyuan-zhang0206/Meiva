from __future__ import annotations

import base64
from datetime import datetime
from enum import StrEnum
from hashlib import sha256
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from base.agents.history.runtime_locators import Digest, Position, source_key
from base.api_contracts.runtime_event import (
    Epoch,
    RuntimeEventKind,
    RuntimeProvenance,
    SourceKey,
    truncate_utc_ms,
)
from base.api_contracts.user_delivery import UserDeliveryMode

MAX_SEAL_EVENTS = 128
MAX_SEAL_EFFECTS = 128
GAP_REASONS = ("withdrawn", "expired", "unrecoverable")
FAULTS = ("auth", "quota", "transport", "rejected", "delivery_unknown", "execution")


def key_bytes(key: str) -> bytes:
    return base64.urlsafe_b64decode(key + "=")


def wire_key(key: bytes) -> str:
    return base64.urlsafe_b64encode(key).decode("ascii").rstrip("=")


def turn_boundary_key(
    agent_id: int, context: UUID, turn: UUID, boundary: Literal["opened", "ended"]
) -> str:
    return source_key(agent_id, str(context), str(turn), f"turn_{boundary}")


def publication_receipt_digest(business_key: str, source_key: bytes, mode: str) -> bytes:
    return sha256(
        b"runtime-publication:v1\0" + mode.encode() + b"\0" + source_key + business_key.encode()
    ).digest()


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


class EffectKind(StrEnum):
    USAGE = "usage"
    PUBLICATION = "publication"


class EffectIntent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: EffectKind
    business_key: str = Field(min_length=1, max_length=512)
    receipt_digest: Digest
    receipt_ref: UUID | None = None
    source_key: SourceKey | None = None
    delivery_mode: UserDeliveryMode | None = None

    @model_validator(mode="after")
    def check_owner(self) -> Self:
        if self.kind is EffectKind.USAGE:
            if self.delivery_mode is not None:
                raise ValueError("Usage has no delivery mode")
        elif (
            self.source_key is None
            or self.receipt_ref is not None
            or self.delivery_mode is None
            or self.delivery_mode is UserDeliveryMode.SDK
        ):
            raise ValueError(
                "Automatic publication requires a reply key and original delivery mode"
            )
        elif bytes.fromhex(self.receipt_digest) != publication_receipt_digest(
            self.business_key, key_bytes(self.source_key), self.delivery_mode.value
        ):
            raise ValueError(
                "The publication effect digest must cover the original delivery identity"
            )
        return self


class SealBatch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    epoch: Epoch
    context_id: UUID
    events: tuple[SealEvent, ...] = Field(max_length=MAX_SEAL_EVENTS)
    effects: tuple[EffectIntent, ...] = Field(default=(), max_length=MAX_SEAL_EFFECTS)

    @model_validator(mode="after")
    def check_epoch(self) -> Self:
        if any(event.epoch != self.epoch for event in self.events):
            raise ValueError("A seal batch must belong to the current epoch")
        return self


class TimelineConflictError(ValueError):
    pass
