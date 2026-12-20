"""Readiness, receipt and claim frames."""

from typing import Literal

from pydantic import Field

from base.api_contracts.harness.version import HarnessFrameModel


class ReadyFrame(HarnessFrameModel):
    type: Literal["ready"] = "ready"
    resumed: bool
    thread_id: int = Field(gt=0)


class AcceptedFrame(HarnessFrameModel):
    type: Literal["accepted"] = "accepted"
    input_keys: tuple[str, ...] = Field(min_length=1)


class StartedFrame(HarnessFrameModel):
    type: Literal["started"] = "started"
    opening_key: str | None
    turn_id: str = Field(min_length=1)


class ClaimedFrame(HarnessFrameModel):
    type: Literal["claimed"] = "claimed"
    turn_id: str = Field(min_length=1)
    input_keys: tuple[str, ...] = Field(min_length=1)


class RejectedFrame(HarnessFrameModel):
    type: Literal["rejected"] = "rejected"
    input_key: str = Field(min_length=1)
    detail: str = Field(min_length=1)
