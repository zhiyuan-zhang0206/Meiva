from __future__ import annotations

import base64
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from base.api_contracts.runtime_event import (
    MAX_SEQ,
    AgentId,
    ConfirmedSeq,
    Epoch,
    SourceKey,
    require_integer_version,
)

Position = Annotated[int, Field(strict=True, ge=0, le=MAX_SEQ)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
RecordHarness = Literal["claude_code", "codex", "antigravity"]

# meiva:link base/agents/history/docs/range-read-contracts.md
MAX_BODY_BATCH = 128
RECORD_BODY_WIRE_VERSION = 1
RecordBodyWireVersion = Annotated[Literal[1], BeforeValidator(require_integer_version)]
RECORD_BODY_CAPABILITY = "runtime_record_body_versions"


def _canonical(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=True).encode()


def source_key(agent_id: int, source: str, entity: str, variant: str) -> str:
    digest = sha256(
        b"meiva.runtime-event.source.v1\0" + _canonical([agent_id, source, entity, variant])
    )
    return base64.urlsafe_b64encode(digest.digest()).rstrip(b"=").decode("ascii")


def anchor_digest(row: Mapping[str, object]) -> str:
    return sha256(b"meiva.runtime-event.anchor.v1\0" + _canonical(dict(row))).hexdigest()


class BodyIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: ConfirmedSeq
    source_key: SourceKey


class RecordBodyLocator(BodyIdentity):
    start: Position
    end: Position
    block: Position
    anchor: Digest

    @model_validator(mode="after")
    def check_extent(self) -> Self:
        if self.start >= self.end:
            raise ValueError("A record row must have a positive extent")
        return self


class RecordBodyRange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    wire_version: RecordBodyWireVersion
    agent_id: AgentId
    epoch: Epoch
    harness: RecordHarness
    session_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,255}$")
    binding_id: UUID
    binding_revision: Position
    placement_revision: Position
    record_revision: str = Field(min_length=1, max_length=256)
    floor: Position
    sealed_end: Position
    seal_anchor: Digest

    @model_validator(mode="after")
    def check_extent(self) -> Self:
        if self.floor > self.sealed_end:
            raise ValueError("A record floor exceeds its sealed end")
        return self


def validate_record_locators(
    locators: tuple[RecordBodyLocator, ...], *, floor: int, sealed_end: int
) -> None:
    if any(not floor <= row.start < row.end <= sealed_end for row in locators):
        raise ValueError("A record locator is outside the sealed extent")
    if len({row.seq for row in locators}) != len(locators) or len(
        {row.source_key for row in locators}
    ) != len(locators):
        raise ValueError("Repeated event identity in body batch")


class RecordBodyBatch(RecordBodyRange):
    locators: tuple[RecordBodyLocator, ...] = Field(min_length=1, max_length=MAX_BODY_BATCH)

    @model_validator(mode="after")
    def check_scope(self) -> Self:
        validate_record_locators(self.locators, floor=self.floor, sealed_end=self.sealed_end)
        return self


class NativeBodyLocator(BodyIdentity):
    position: Position
    block: Position
    anchor: Digest


class NativeBodyBatch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    agent_id: AgentId
    epoch: Epoch
    checkpoint_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    floor: Position
    sealed_end: Position
    locators: tuple[NativeBodyLocator, ...] = Field(min_length=1, max_length=MAX_BODY_BATCH)

    @model_validator(mode="after")
    def check_scope(self) -> Self:
        if any(not self.floor <= row.position < self.sealed_end for row in self.locators):
            raise ValueError("A native locator is outside the sealed extent")
        if len({row.seq for row in self.locators}) != len(self.locators) or len(
            {row.source_key for row in self.locators}
        ) != len(self.locators):
            raise ValueError("Repeated event identity in body batch")
        return self


_TIMELINE_PENDING_PREFIX = "timeline-row:"


@dataclass(frozen=True, slots=True)
class PendingRevision:
    start: int
    end: int
    digest: str


@dataclass(frozen=True, slots=True)
class TimelinePending:
    start: int
    end: int
    digest: str
    turn_id: UUID
    identity: str | None = None
    following: PendingRevision | None = None

    def relocate(self, locate: Callable[[str, int], PendingRevision]) -> TimelinePending:
        row = locate(self.digest, self.start)
        following = (
            locate(self.following.digest, self.following.start)
            if self.following is not None
            else None
        )
        return replace(self, start=row.start, end=row.end, digest=row.digest, following=following)

    def ref(self) -> str:
        locator = f"{_TIMELINE_PENDING_PREFIX}{self.start}:{self.end}:{self.digest}:{self.turn_id}"
        if self.identity is not None:
            locator = f"{locator}:{self.identity}"
        if self.following is None:
            return locator
        return f"{locator}|{self.following.start}:{self.following.end}:{self.following.digest}"

    @staticmethod
    def is_ref(ref: str) -> bool:
        return ref.startswith(_TIMELINE_PENDING_PREFIX)

    @classmethod
    def parse(cls, ref: str) -> TimelinePending:
        locator, sep, next_locator = ref.partition("|")
        start, end, digest, turn, *identity = locator.removeprefix(_TIMELINE_PENDING_PREFIX).split(
            ":", 4
        )
        following = None
        if sep:
            next_start, next_end, next_digest = next_locator.split(":")
            following = PendingRevision(int(next_start), int(next_end), next_digest)
        return cls(int(start), int(end), digest, UUID(turn), next(iter(identity), None), following)
