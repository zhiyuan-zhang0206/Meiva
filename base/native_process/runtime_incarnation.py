"""The Meiva Harness process identity and its stop and checkpoint-seal records."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


@dataclass(frozen=True)
class RuntimeIncarnation:
    agent_id: int
    generation: UUID
    owner: UUID

    def require_agent(self, agent_id: int) -> RuntimeIncarnation:
        """Validate the process identity before using its authority."""
        if self.agent_id != agent_id:
            raise RuntimeError("runtime incarnation belongs to a different agent")
        return self


MEIVA_HARNESS_CHECKPOINT_CHANNEL = "meiva_harness_checkpoint"
MEIVA_HARNESS_CHECKPOINT_METADATA = "meiva_harness_checkpoint"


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


type StopKind = Literal["interrupt", "restart", "stall"]


class StopRequest(BaseModel):
    model_config = ConfigDict(frozen=True)
    command_id: int
    kind: StopKind
    turn: int
    reason: InterruptReason
    source: str
    deadline: datetime


class StopReceipt(BaseModel):
    model_config = ConfigDict(frozen=True)
    request: StopRequest
    state: Literal["stopped", "target_gone"]


class CheckpointSeal(BaseModel):
    model_config = ConfigDict(frozen=True)
    agent_id: int
    turn: int
    final: bool
    verdicts: tuple[RowVerdict, ...]
    context_window: int | None = Field(default=None, gt=0)
    first_stop: StopRequest | None = None
    stop_receipts: tuple[StopReceipt, ...] = ()
