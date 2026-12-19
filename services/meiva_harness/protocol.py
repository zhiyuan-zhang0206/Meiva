"""Agent Runtime Protocol (ARP) frames between the host and the Meiva Harness process.

Frames are one JSON object per line: input and interrupt frames travel host to harness on
stdin; accepted, result and error frames travel harness to host on stdout. Every model is
closed and strictly validated: an unknown type, field or value fails the boundary.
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


class InputFrame(_Wire):
    type: Literal["input"] = "input"
    input_key: str = Field(min_length=1, max_length=1024)
    input_uuid: Annotated[str, Field(pattern=r"^[0-9a-f-]{36}$")]
    inbox_id: int = Field(gt=0, le=MAX_SEQ)
    kind: Literal["chat"] = "chat"
    text: str
    source: str = Field(min_length=1)
    created_at: AwareDatetime | None = None
    claimed_at: AwareDatetime
    peer: InboundPeerFrame | None = None
    attachment_notice: str | None = None
    label: str | None = None
    open_questions: tuple[OpenQuestion, ...] = ()
    opening_notes: tuple[OpeningNote, ...] = ()
    hosted_context: HostedContextFrame | None = None

    @model_validator(mode="after")
    def validate_input_uuid(self) -> InputFrame:
        if self.input_uuid != input_uuid(self.input_key):
            raise ValueError("input_uuid does not match the deterministic input_key uuid")
        return self


class InterruptFrame(_Wire):
    type: Literal["interrupt"] = "interrupt"


class InputEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    root: InputFrame


type LaunchableFrame = InputFrame | InterruptFrame
_LAUNCHABLE: TypeAdapter[LaunchableFrame] = TypeAdapter(LaunchableFrame)


def parse_host_frame(raw: bytes) -> LaunchableFrame:
    return _LAUNCHABLE.validate_json(raw)


class AcceptedFrame(_Wire):
    type: Literal["accepted"] = "accepted"
    input_keys: tuple[str, ...] = ()


class ResultFrame(_Wire):
    type: Literal["result"] = "result"
    status: Literal["completed", "interrupted"]
    checkpoint_id: str = Field(min_length=1, max_length=256)
    inbox_id: int = Field(gt=0, le=MAX_SEQ)
    turn: int = Field(ge=1)
    input_keys: tuple[str, ...] = ()
    detail: str | None = None


class ErrorFrame(_Wire):
    type: Literal["error"] = "error"
    phase: Literal["before_accept", "after_accept"]
    detail: str = Field(min_length=1)


type HarnessFrame = AcceptedFrame | ResultFrame | ErrorFrame
_HARNESS: TypeAdapter[HarnessFrame] = TypeAdapter(HarnessFrame)


def parse_harness_frame(raw: bytes) -> HarnessFrame:
    return _HARNESS.validate_json(raw)


def dump_frame(frame: BaseModel) -> bytes:
    return frame.model_dump_json().encode("utf-8") + b"\n"


__all__ = [
    "AcceptedFrame",
    "AncestorFrame",
    "ErrorFrame",
    "HarnessFrame",
    "HostedContextFrame",
    "InboundPeerFrame",
    "InputEnvelope",
    "InputFrame",
    "InterruptFrame",
    "LaunchableFrame",
    "OpeningNote",
    "ResultFrame",
    "dump_frame",
    "input_uuid",
    "parse_harness_frame",
    "parse_host_frame",
]
