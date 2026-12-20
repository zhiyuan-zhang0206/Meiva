"""Committed outcome, compaction and terminal error frames."""

from typing import Literal

from pydantic import Field

from base.api_contracts.harness.results import CommittedTurn, ContextReading
from base.api_contracts.harness.version import HarnessFrameModel


class ResultFrame(HarnessFrameModel):
    type: Literal["result"] = "result"
    turn_id: str = Field(min_length=1)
    committed: CommittedTurn
    lost_keys: tuple[str, ...] = ()
    detail: str | None = None


class CompactedFrame(HarnessFrameModel):
    type: Literal["compacted"] = "compacted"
    command_id: int = Field(gt=0)
    error: str | None = None
    context: ContextReading | None = None


class ErrorFrame(HarnessFrameModel):
    type: Literal["error"] = "error"
    phase: Literal["before_accept", "after_accept"]
    detail: str = Field(min_length=1)
