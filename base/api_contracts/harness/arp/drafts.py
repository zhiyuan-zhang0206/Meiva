"""ARP drafts events."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pydantic import with_config

from base.api_contracts.harness.timeline_item import TimelineItem
from base.api_contracts.harness.version import ARP_CONFIG, Nonempty


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class ReasoningDelta:
    turn_id: Nonempty
    text: str
    block: Nonempty | None = None
    type: Literal["reasoning_delta"] = field(default="reasoning_delta", kw_only=True)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class ReasoningText:
    turn_id: Nonempty
    text: str
    block: Nonempty | None = None
    already_streamed: bool = False
    type: Literal["reasoning_text"] = field(default="reasoning_text", kw_only=True)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class TextDelta:
    turn_id: Nonempty
    text: str
    block: Nonempty | None = None
    reply_evidence: Literal["codex_reply", "agy_foreground_record"] | None = None
    type: Literal["text_delta"] = field(default="text_delta", kw_only=True)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class TextBlockCompleted:
    turn_id: Nonempty
    block: Nonempty
    kind: Literal["reasoning", "reply"]
    type: Literal["text_block_completed"] = field(default="text_block_completed", kw_only=True)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class AssistantText:
    turn_id: Nonempty
    text: str
    input_keys: tuple[str, ...] = ()
    generation: int = 0
    block: Nonempty | None = None
    already_streamed: bool = False
    record_only: bool = False
    type: Literal["assistant_text"] = field(default="assistant_text", kw_only=True)


# meiva:note
# A populated `parent_tool_use_id` identifies a child frame at the consumer boundary.
# The provider adapters emit parent tools with this field unset.
# meiva:link base/lm/harness/docs/subagent-text.md
@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class ToolUse:
    turn_id: Nonempty
    tool_use_id: Nonempty
    name: str
    tool_input: dict[str, object]
    parent_tool_use_id: str | None = None
    block: Nonempty | None = None
    record_input_key: str | None = field(default=None, kw_only=True, repr=False)
    type: Literal["tool_use"] = field(default="tool_use", kw_only=True)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class ToolResult:
    turn_id: Nonempty
    tool_use_id: Nonempty
    is_error: bool
    content: str
    parent_tool_use_id: str | None = None
    block: Nonempty | None = None
    type: Literal["tool_result"] = field(default="tool_result", kw_only=True)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class ToolProgress:
    """Intermediate progress message emitted while a long-running tool call executes."""

    turn_id: Nonempty
    tool_use_id: Nonempty
    message: str
    type: Literal["tool_progress"] = field(default="tool_progress", kw_only=True)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class TimelineItemAdded:
    """A finished item in the form and under the id its record will carry."""

    turn_id: Nonempty
    item: TimelineItem
    type: Literal["timeline_item_added"] = field(default="timeline_item_added", kw_only=True)


def command_output_text(output: str, exit_code: int | None) -> str:
    if exit_code is None or exit_code == 0:
        return output
    return f"Exit status {exit_code}\n{output}".rstrip()


def is_droppable(event: object) -> bool:
    return isinstance(event, (TextDelta, ReasoningDelta, ToolProgress))
