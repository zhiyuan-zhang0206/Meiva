"""Agent Runtime Protocol (ARP) frames between the host and the Meiva Harness process.

Each line is a closed JSON command on stdin or a session event on stdout.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid5

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    model_validator,
)

from base.agents.questions.model import OpenQuestion
from base.api_contracts.runtime_event import MAX_SEQ

_INPUT_UUID_NAMESPACE = UUID("0f4e8e2c-6a3b-4c8d-9a56-2f9c1b7d4e31")


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def input_uuid(input_key: str) -> str:
    """The deterministic uuid an input is delivered under in ``consumed_inputs``."""
    if not input_key.strip():
        raise ValueError("an input key needs a value")
    return str(uuid5(_INPUT_UUID_NAMESPACE, input_key))


class InboundPeerFrame(_Wire):
    alias: int | None = Field(default=None, gt=0, le=MAX_SEQ)
    label: str | None = None
    schedule_id: str | None = None


class AncestorFrame(_Wire):
    agent_id: int = Field(gt=0, le=MAX_SEQ)
    label: str | None = None
    host: str | None = None
    depth: int = Field(ge=1)
    workspace: Path | None = None


class HostedContextFrame(_Wire):
    """The MMH standing-context facts the harness cannot read from the host databases."""

    workspace: Path
    shared_memory: Path
    local_host: str = Field(min_length=1)
    ancestors: tuple[AncestorFrame, ...] = ()


class OpeningNote(_Wire):
    """One host-composed opening note, carried as a human message."""

    content: str | list[str | dict[str, JsonValue]]
    additional_kwargs: dict[str, JsonValue] = Field(default_factory=dict)
    response_metadata: dict[str, JsonValue] = Field(default_factory=dict)
    name: str | None = None
    id: str | None = None


class _PromptFrame(_Wire):
    label: str | None = None
    open_questions: tuple[OpenQuestion, ...] = ()
    hosted_context: HostedContextFrame | None = None


class InputMember(_Wire):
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


class SteerFrame(_Wire):
    type: Literal["steer"] = "steer"
    turn_id: str = Field(min_length=1)
    input: InputFrame


class InterruptFrame(_Wire):
    type: Literal["interrupt"] = "interrupt"
    turn_id: str = Field(min_length=1)


class CompactFrame(_PromptFrame):
    type: Literal["compact"] = "compact"
    command_id: int = Field(gt=0)
    claimed_at: AwareDatetime


type LaunchableFrame = Annotated[
    InputFrame | SteerFrame | InterruptFrame | CompactFrame, Field(discriminator="type")
]
_LAUNCHABLE: TypeAdapter[LaunchableFrame] = TypeAdapter(LaunchableFrame)


def parse_host_frame(raw: bytes) -> LaunchableFrame:
    return _LAUNCHABLE.validate_json(raw)


class ReadyFrame(_Wire):
    type: Literal["ready"] = "ready"
    thread_id: int = Field(gt=0)


class AcceptedFrame(_Wire):
    type: Literal["accepted"] = "accepted"
    input_keys: tuple[str, ...] = Field(min_length=1)


class StartedFrame(_Wire):
    type: Literal["started"] = "started"
    turn_id: str = Field(min_length=1)


class ClaimedFrame(_Wire):
    type: Literal["claimed"] = "claimed"
    turn_id: str = Field(min_length=1)
    input_keys: tuple[str, ...] = Field(min_length=1)


class RejectedFrame(_Wire):
    type: Literal["rejected"] = "rejected"
    input_key: str = Field(min_length=1)
    detail: str = Field(min_length=1)


class MessageDeltaFrame(_Wire):
    type: Literal["message_delta"] = "message_delta"
    turn_id: str = Field(min_length=1)
    block: str = Field(min_length=1)
    kind: Literal["reply", "reasoning"]
    text: str = Field(min_length=1)


class MessageBlockEndedFrame(_Wire):
    type: Literal["message_block_ended"] = "message_block_ended"
    turn_id: str = Field(min_length=1)
    block: str = Field(min_length=1)
    kind: Literal["reply", "reasoning"]


class ToolStartedFrame(_Wire):
    type: Literal["tool_started"] = "tool_started"
    turn_id: str = Field(min_length=1)
    tool_call_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: dict[str, JsonValue]


class ToolEndedFrame(_Wire):
    type: Literal["tool_ended"] = "tool_ended"
    turn_id: str = Field(min_length=1)
    tool_call_id: str = Field(min_length=1)
    failed: bool
    text: str


class ResultFrame(_Wire):
    type: Literal["result"] = "result"
    turn_id: str = Field(min_length=1)
    status: Literal["completed", "interrupted"]
    checkpoint_id: str = Field(min_length=1, max_length=256)
    inbox_id: int = Field(gt=0, le=MAX_SEQ)
    turn: int = Field(ge=1)
    input_keys: tuple[str, ...] = ()
    lost_keys: tuple[str, ...] = ()
    detail: str | None = None
    used_tokens: int | None = Field(default=None, ge=0)


class CompactedFrame(_Wire):
    type: Literal["compacted"] = "compacted"
    command_id: int = Field(gt=0)
    error: str | None = None
    used_tokens: int | None = Field(default=None, ge=0)


class ErrorFrame(_Wire):
    type: Literal["error"] = "error"
    phase: Literal["before_accept", "after_accept"]
    detail: str = Field(min_length=1)


type HarnessFrame = Annotated[
    ReadyFrame
    | AcceptedFrame
    | StartedFrame
    | ClaimedFrame
    | RejectedFrame
    | MessageDeltaFrame
    | MessageBlockEndedFrame
    | ToolStartedFrame
    | ToolEndedFrame
    | ResultFrame
    | CompactedFrame
    | ErrorFrame,
    Field(discriminator="type"),
]
_HARNESS: TypeAdapter[HarnessFrame] = TypeAdapter(HarnessFrame)


def parse_harness_frame(raw: bytes) -> HarnessFrame:
    return _HARNESS.validate_json(raw)


def dump_frame(frame: BaseModel) -> bytes:
    return frame.model_dump_json().encode("utf-8") + b"\n"


__all__ = [
    "AcceptedFrame",
    "AncestorFrame",
    "ClaimedFrame",
    "CompactFrame",
    "CompactedFrame",
    "ErrorFrame",
    "HarnessFrame",
    "HostedContextFrame",
    "InboundPeerFrame",
    "InputFrame",
    "InputMember",
    "InterruptFrame",
    "LaunchableFrame",
    "MessageBlockEndedFrame",
    "MessageDeltaFrame",
    "OpeningNote",
    "ReadyFrame",
    "RejectedFrame",
    "ResultFrame",
    "StartedFrame",
    "SteerFrame",
    "ToolEndedFrame",
    "ToolStartedFrame",
    "dump_frame",
    "input_uuid",
    "parse_harness_frame",
    "parse_host_frame",
]
