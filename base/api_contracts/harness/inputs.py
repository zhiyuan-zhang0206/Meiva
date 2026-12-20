"""Host input and control frames."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, model_validator

from base.api_contracts.harness.notes import HostedContextFrame, OpeningNote
from base.api_contracts.harness.question import OpenQuestion
from base.api_contracts.harness.results import input_uuid
from base.api_contracts.harness.version import HarnessFrameModel, HarnessWire
from base.api_contracts.runtime_event import MAX_SEQ


class InboundPeerFrame(HarnessWire):
    alias: int | None = Field(default=None, gt=0, le=MAX_SEQ)
    label: str | None = None
    schedule_id: str | None = None


class _PromptFrame(HarnessFrameModel):
    label: str | None = None
    open_questions: tuple[OpenQuestion, ...] = ()
    hosted_context: HostedContextFrame | None = None


class InputMember(HarnessWire):
    text: str
    source: str = Field(min_length=1)
    created_at: AwareDatetime | None = None
    peer: InboundPeerFrame | None = None
    attachment_notice: str | None = None


class InputFrame(_PromptFrame, InputMember):
    type: Literal["input"] = "input"
    input_key: str = Field(min_length=1, max_length=1024)
    input_uuid: Annotated[str, Field(pattern=r"^[0-9a-f-]{36}$")]
    inbox_id: int = Field(gt=0, le=MAX_SEQ)
    claimed_at: AwareDatetime
    opening_notes: tuple[OpeningNote, ...] = ()
    followers: tuple[InputMember, ...] = ()

    @model_validator(mode="after")
    def validate_input_uuid(self) -> InputFrame:
        if self.input_uuid != input_uuid(self.input_key):
            raise ValueError("input_uuid does not match the deterministic input_key uuid")
        return self


class SteerFrame(HarnessFrameModel):
    type: Literal["steer"] = "steer"
    turn_id: str = Field(min_length=1)
    input: InputFrame


class InterruptFrame(HarnessFrameModel):
    type: Literal["interrupt"] = "interrupt"
    turn_id: str = Field(min_length=1)


class CompactFrame(_PromptFrame):
    type: Literal["compact"] = "compact"
    command_id: int = Field(gt=0)
    claimed_at: AwareDatetime
