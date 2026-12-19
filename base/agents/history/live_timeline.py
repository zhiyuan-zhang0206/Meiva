"""The live Chat timeline page a host serves the web client.

One definition for both sides: the host checks every row it serves against these models, and
`scripts/codegen` generates the web client's TypeScript types and runtime validators from them.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from base.agents.history.live_cursor import (
    MAX_TIMELINE_CURSOR_LENGTH,
    LiveCursor,
)
from base.agents.history.timeline_item import TimelineItem
from base.agents.messages.quote import HostChatQuote
from base.agents.upload_delivery.host_attachments import AttachmentInfo
from base.api_contracts.inbox_delivery import StrictInboxDelivery
from base.api_contracts.live_chat import AttachedRunStatus
from base.api_contracts.runtime_event import MAX_SEQ, ConfirmedSeq

UtcInstant = Annotated[
    str, Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$")
]
InboxId = Annotated[int, Field(ge=1, le=MAX_SEQ)]
BrowserSendId = Annotated[
    str,
    Field(
        pattern=r"^web-send:[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
    ),
]
PriorCursor = Annotated[str, Field(pattern=r"^[0-9a-z:]{1,234}$")]
TimelineKeyText = Annotated[str, Field(min_length=1, max_length=MAX_TIMELINE_CURSOR_LENGTH)]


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
    """A turn the agent's CLI ran by itself, placed by its stored sequence."""

    timeline_key: TimelineKeyText
    timeline_seq: ConfirmedSeq
    entry_kind: Literal["cli_turn"]
    publication_id: InboxId
    publication_id_decimal: ConfirmedSeq
    result: dict[str, object]
    reply: str | None
    reply_created_at: UtcInstant
    reply_unavailable: Literal[True] | None = Field(default=None, exclude_if=_omitted)


class LiveTimelineEntry(_Row):
    """One inbox row of an agent's timeline: its input, its turn, and its reply."""

    timeline_key: TimelineKeyText
    timeline_seq: ConfirmedSeq | None = Field(default=None, exclude_if=_omitted)
    inbox_id: InboxId
    inbox_id_decimal: ConfirmedSeq
    status: Literal["received", "running", "completed", "failed", "reconciliation_required"]
    delivery: StrictInboxDelivery | None = Field(default=None, exclude_if=_omitted)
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
    result: dict[str, object] | None = None
    publication_id: InboxId | None = None
    publication_id_decimal: ConfirmedSeq | None = None
    publication_seq: ConfirmedSeq | None = Field(default=None, exclude_if=_omitted)
    failure_reason: str | None = None
    failure_detail: str | None = None
    reply_created_at: UtcInstant | None = Field(default=None, exclude_if=_omitted)
    reply_unavailable: Literal[True] | None = Field(default=None, exclude_if=_omitted)
    started_at: UtcInstant | None = Field(default=None, exclude_if=_omitted)
    ended_at: UtcInstant | None = Field(default=None, exclude_if=_omitted)
    work_items: tuple[LiveWorkItem, ...] | None = Field(default=None, exclude_if=_omitted)
    native_items: tuple[TimelineItem, ...] | None = Field(default=None, exclude_if=_omitted)
    linked_inbox_id: InboxId | None = Field(default=None, exclude_if=_omitted)
    display_id: InboxId | None = Field(default=None, exclude_if=_omitted)
    suggestions: tuple[str, ...] | None = Field(default=None, exclude_if=_omitted)


class LivePriorMessage(_Row):
    """A message the agent's earlier incarnation exchanged, before its live timeline."""

    id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    role: Literal["user", "assistant"]
    content: str
    created_at: UtcInstant


class LiveTimelinePage(_Row):
    """One live Chat timeline page; one opaque cursor continues in either direction."""

    entries: tuple[LiveTimelineEntry | LiveCliTurn, ...]
    next_cursor: LiveCursor | None
    attached_run_status: AttachedRunStatus | None = Field(default=None, exclude_if=_omitted)
    server_now: UtcInstant | None = Field(default=None, exclude_if=_omitted)
    prior_messages: tuple[LivePriorMessage, ...] | None = Field(default=None, exclude_if=_omitted)
    next_before_prior_id: PriorCursor | None = Field(default=None, exclude_if=_omitted)


@dataclass(slots=True)
class PageAssembly[Entry, Position]:
    """Pack complete groups in source order and continue from the last group accepted."""

    byte_limit: int | None
    entries: list[Entry] = field(default_factory=list, init=False)
    _position: Position | None = field(default=None, init=False)
    _bytes: int = field(default=0, init=False)

    @property
    def full(self) -> bool:
        return self.byte_limit is not None and self._bytes >= self.byte_limit

    def append(self, group: Sequence[Entry], *, before: Position, size: int) -> bool:
        total = self._bytes + size
        if self.entries and self.byte_limit is not None and total > self.byte_limit:
            return False
        self.entries.extend(group)
        self._position, self._bytes = before, total
        return True

    def continuation(self, *, more: bool) -> Position | None:
        return self._position if more else None
