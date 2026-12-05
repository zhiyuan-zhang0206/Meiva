"""The admitted runtime's ownership token, never inferred from an agent id.

Admission must commit before binding a token; reading a replacement's token
from the DB on an exit path would defeat the fence.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

HOSTED_WRITE_ACTIVATION_VERSION = 1


# meiva:note
# Raised when a checkpoint write or runtime operation is attempted with a stale or unadmitted runner owner.
class StaleIncarnationError(RuntimeError):
    pass


@dataclass(frozen=True)
class RuntimeWriteLease:
    id: UUID
    machine: str
    harness: str
    epoch: int | None
    session_id: str | None
    activation_version: int


@dataclass(frozen=True)
class RuntimeIncarnation:
    agent_id: int
    generation: UUID
    owner: UUID
    write_lease: RuntimeWriteLease | None = None

    def require_agent(self, agent_id: int) -> RuntimeIncarnation:
        """Validate the explicit original admission before using its authority."""
        if self.agent_id != agent_id:
            raise RuntimeError("runtime incarnation belongs to a different agent")
        return self


NATIVE_CHECKPOINT_CHANNEL = "native_checkpoint"
NATIVE_CHECKPOINT_METADATA = "native_checkpoint"


NATIVE_STOP_TARGET = "native_stop_target"


class NativeInterruptTarget(BaseModel):
    model_config = ConfigDict(frozen=True)
    generation: UUID
    lease_id: UUID
    admission_at: datetime


class InterruptReason(StrEnum):
    USER = "user"
    SYSTEM = "system"
    RESTART = "restart"

    @classmethod
    def for_control(cls, kind: str, source: str) -> InterruptReason:
        if kind == "restart":
            return cls.RESTART
        return cls.USER if source == "user" else cls.SYSTEM


class RowDisposition(StrEnum):
    CONSUME = "consume"
    DEFER = "defer"
    UNKNOWN = "unknown"


class ClaimAttempt(BaseModel):
    model_config = ConfigDict(frozen=True)
    row_id: int
    claimed_at: datetime


class RowVerdict(BaseModel):
    model_config = ConfigDict(frozen=True)
    attempt: ClaimAttempt
    disposition: RowDisposition


type StopKind = Literal["interrupt", "restart", "terminate", "self_restart", "stall", "shutdown"]


@dataclass(frozen=True, slots=True)
class StopTarget:
    generation: UUID | int | None
    owner_id: UUID | str | None
    turn: int | str | None = None

    def matches_owner(self, generation: UUID | int | None, owner_id: UUID | str | None) -> bool:
        return (
            self.generation not in (None, 0)
            and bool(self.owner_id)
            and self.generation == generation
            and self.owner_id == owner_id
        )

    def matches_turn(self, other: StopTarget) -> bool:
        return (
            self.matches_owner(other.generation, other.owner_id)
            and self.turn is not None
            and self.turn == other.turn
        )


class StopRequest(BaseModel):
    model_config = ConfigDict(frozen=True)
    command_id: int
    kind: StopKind
    reason: InterruptReason
    source: str
    lease_id: UUID
    generation: UUID
    turn: int
    scope: Literal["foreground", "session"]
    deadline: datetime
    admission_at: datetime

    @property
    def target(self) -> StopTarget:
        return StopTarget(self.generation, self.lease_id, self.turn)


class StopReceipt(BaseModel):
    model_config = ConfigDict(frozen=True)
    request: StopRequest
    state: Literal["stopped", "target_gone", "fenced"]


class CheckpointSeal(BaseModel):
    model_config = ConfigDict(frozen=True)
    agent_id: int
    lease_id: UUID
    turn: int
    final: bool
    verdicts: tuple[RowVerdict, ...]
    first_stop: StopRequest | None = None
    stop_receipts: tuple[StopReceipt, ...] = ()
