"""Ephemeral Meiva Harness draft frames."""

from typing import Literal

from pydantic import Field, JsonValue

from base.api_contracts.harness.version import HarnessFrameModel


class MessageDeltaFrame(HarnessFrameModel):
    type: Literal["message_delta"] = "message_delta"
    turn_id: str = Field(min_length=1)
    block: str = Field(min_length=1)
    kind: Literal["reply", "reasoning"]
    text: str = Field(min_length=1)


class MessageBlockEndedFrame(HarnessFrameModel):
    type: Literal["message_block_ended"] = "message_block_ended"
    turn_id: str = Field(min_length=1)
    block: str = Field(min_length=1)
    kind: Literal["reply", "reasoning"]


class ToolStartedFrame(HarnessFrameModel):
    type: Literal["tool_started"] = "tool_started"
    turn_id: str = Field(min_length=1)
    tool_call_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: dict[str, JsonValue]


class ToolEndedFrame(HarnessFrameModel):
    type: Literal["tool_ended"] = "tool_ended"
    turn_id: str = Field(min_length=1)
    tool_call_id: str = Field(min_length=1)
    failed: bool
    text: str
