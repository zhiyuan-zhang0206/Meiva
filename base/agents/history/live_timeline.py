"""The live Chat timeline page a host serves the web client.

One definition for both sides: the host checks every row it serves against these models, and
`scripts/codegen` generates the web client's TypeScript types and runtime validators from them.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from base.agents.history.timeline_item import TimelineItem
from base.agents.messages.quote import HostChatQuote
from base.agents.upload_delivery.host_attachments import AttachmentInfo
from base.api_contracts.runtime_event import MAX_SEQ, ConfirmedSeq

type UtcInstant = Annotated[
    str, Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$")
]
type InboxId = Annotated[int, Field(ge=1, le=MAX_SEQ)]
type Generation = Annotated[int, Field(ge=0, le=MAX_SEQ)]
type BrowserSendId = Annotated[
    str,
    Field(
        pattern=r"^web-send:[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
    ),
]
type PriorCursor = Annotated[str, Field(pattern=r"^[0-9a-z:]{1,234}$")]


def _omitted(value: object) -> bool:
    return value is None


class _Row(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class LiveWorkItem(TimelineItem):
    """One step of a turn's work, as the timeline item it renders."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)

    kind: Literal["agent_reasoning", "agent_code", "code_output", "agent_chat"]  # pyright: ignore[reportIncompatibleVariableOverride]
    item_id: Annotated[str, Field(min_length=1)]
    created_at: UtcInstant | None = Field(default=None, exclude_if=_omitted)
    started_at: UtcInstant | None = Field(default=None, exclude_if=_omitted)
    ended_at: UtcInstant | None = Field(default=None, exclude_if=_omitted)
    # An external agent's steps carry neither flag. The client then shows a step's time when it has
    # one and does not treat the step as user-facing.
    show_timestamp: bool | None = Field(default=None, exclude_if=_omitted)  # pyright: ignore[reportIncompatibleVariableOverride]
    user_facing: bool | None = Field(default=None, exclude_if=_omitted)  # pyright: ignore[reportIncompatibleVariableOverride]


class LiveCliTurn(_Row):
    """A turn the agent's CLI ran by itself; it rides on the inbox row it follows."""

    publication_id: InboxId
    publication_id_decimal: ConfirmedSeq
    generation: Generation
    result: dict[str, JsonValue]
    reply: str | None
    reply_created_at: UtcInstant
    reply_unavailable: Literal[True] | None = Field(default=None, exclude_if=_omitted)


class LiveTimelineEntry(_Row):
    """One inbox row of an agent's timeline: its input, its turn, and the CLI turns after it."""

    inbox_id: InboxId
    inbox_id_decimal: ConfirmedSeq
    generation: Generation
    status: Literal["received", "running", "completed", "failed", "reconciliation_required"]
    input: str
    reply: str | None
    entry_kind: Literal["turn", "display_to_user"] | None = Field(default=None, exclude_if=_omitted)
    kind: str | None = Field(default=None, exclude_if=_omitted)
    input_source: Literal["operator", "other"] | None = Field(default=None, exclude_if=_omitted)
    input_origin: str | None = Field(default=None, exclude_if=_omitted)
    input_sender_label: str | None = Field(default=None, exclude_if=_omitted)
    input_sender_alias: ConfirmedSeq | None = Field(default=None, exclude_if=_omitted)
    input_created_at: UtcInstant | None = Field(default=None, exclude_if=_omitted)
    foreground_inbox_id: InboxId | None = Field(default=None, exclude_if=_omitted)
    quote: HostChatQuote | None = Field(default=None, exclude_if=_omitted)
    attachments: tuple[AttachmentInfo, ...] | None = Field(default=None, exclude_if=_omitted)
    browser_send_id: BrowserSendId | None = Field(default=None, exclude_if=_omitted)
    cancel_requested: bool | None = Field(default=None, exclude_if=_omitted)
    result: dict[str, JsonValue] | None = None
    publication_id: InboxId | None = None
    publication_id_decimal: ConfirmedSeq | None = None
    failure_reason: str | None = None
    reply_created_at: UtcInstant | None = Field(default=None, exclude_if=_omitted)
    reply_unavailable: Literal[True] | None = Field(default=None, exclude_if=_omitted)
    started_at: UtcInstant | None = Field(default=None, exclude_if=_omitted)
    ended_at: UtcInstant | None = Field(default=None, exclude_if=_omitted)
    work_items: tuple[LiveWorkItem, ...] | None = Field(default=None, exclude_if=_omitted)
    cli_turns: tuple[LiveCliTurn, ...] | None = Field(default=None, exclude_if=_omitted)
    display_id: InboxId | None = Field(default=None, exclude_if=_omitted)
    suggestions: tuple[str, ...] | None = Field(default=None, exclude_if=_omitted)


class LivePriorMessage(_Row):
    """A message the agent's earlier incarnation exchanged, before its live timeline."""

    id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    role: Literal["user", "assistant"]
    content: str
    created_at: UtcInstant


class LiveTimelinePage(_Row):
    """A newest-first page; `next_before_id` is the inbox id of its last row, None at the start."""

    entries: tuple[LiveTimelineEntry, ...]
    next_before_id: InboxId | None
    leading_cli_turns: tuple[LiveCliTurn, ...] | None = Field(default=None, exclude_if=_omitted)
    server_now: UtcInstant | None = Field(default=None, exclude_if=_omitted)
    prior_messages: tuple[LivePriorMessage, ...] | None = Field(default=None, exclude_if=_omitted)
    next_before_prior_id: PriorCursor | None = Field(default=None, exclude_if=_omitted)
