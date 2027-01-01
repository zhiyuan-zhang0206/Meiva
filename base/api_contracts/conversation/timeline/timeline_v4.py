"""Flat monotonic-`seq` Timeline v4 wire contracts and SSE stream frames.

All rendered timeline items across Meiva Harness, Managed CLIs, External Bridges, and
cloud agents share one closed 6-kind vocabulary (`TimelineItemKind`), one 5-state
lifecycle (`TimelineItemStatus`), and one flat ordered stream keyed by monotonic display
`seq` (pending inbox items are promoted to tail `seq` on admission into the LLM `messages` list)
and monotonic mutation `rev`.

`system_prompt` never enters the timeline, and `compact_request` is not a top-level kind
(when surfaced by Meiva Harness, it projects as a Layer 2 `system_note`).
"""

from __future__ import annotations

from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, Final, Literal, Self

from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from base.api_contracts.conversation.inbox.inbox_delivery import StrictInboxDelivery
from base.api_contracts.conversation.inbox.quote import HostChatQuote
from base.api_contracts.conversation.timeline.timeline_note_registry import (
    NoteTypeKey,
    StrictHarness,
)
from base.api_contracts.harness.values import AttachedRunStatus, AttachmentInfo
from base.api_contracts.runtime.events import (
    MAX_SEQ,
    ConfirmedSeq,
    ImageDimensions,
    SdkCall,
    Seq,
    TimelineUploadFile,
)
from base.api_contracts.runtime.execution.idempotency import BROWSER_SEND_ID_PATTERN

DEFAULT_TIMELINE_PAGE_LIMIT: Final[int] = 128
MAX_TIMELINE_PAGE_LIMIT: Final[int] = 256
MAX_TIMELINE_PAGE_BYTES: Final[int] = 512 * 1024
MAX_REPLAY_CHANGES: Final[int] = 256
MAX_ITEM_DELTA_BYTES: Final[int] = 128 * 1024
MAX_STREAM_BUFFER_BYTES: Final[int] = 64 * 1024

UtcInstant = Annotated[
    str, Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$")
]
InboxId = Annotated[int, Field(ge=1, le=MAX_SEQ)]
BrowserSendId = Annotated[str, Field(pattern=BROWSER_SEND_ID_PATTERN)]
ItemIdText = Annotated[str, Field(min_length=1, max_length=512)]
TurnIdText = Annotated[str, Field(min_length=1, max_length=256)]


def _omitted(value: object) -> bool:
    return value is None


class _Wire(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class TimelineItemKind(StrEnum):
    """Locked 6-kind closed vocabulary for Timeline v4."""

    USER_MESSAGE = "user_message"
    ASSISTANT_MESSAGE = "assistant_message"
    REASONING = "reasoning"
    TOOL_CALL = "tool_call"
    TOOL_CALL_OUTPUT = "tool_call_output"
    SYSTEM_NOTE = "system_note"


STREAMABLE_TIMELINE_KINDS: Final[frozenset[TimelineItemKind]] = frozenset(
    {
        TimelineItemKind.ASSISTANT_MESSAGE,
        TimelineItemKind.REASONING,
        TimelineItemKind.TOOL_CALL_OUTPUT,
    }
)


class TimelineItemStatus(StrEnum):
    """5-state monotonic lifecycle for timeline items."""

    PENDING = "pending"
    STREAMING = "streaming"
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


_ALLOWED_STATUS_TRANSITIONS: Final[
    MappingProxyType[TimelineItemStatus, frozenset[TimelineItemStatus]]
] = MappingProxyType(
    {
        TimelineItemStatus.PENDING: frozenset(TimelineItemStatus),
        TimelineItemStatus.STREAMING: frozenset(
            {
                TimelineItemStatus.STREAMING,
                TimelineItemStatus.COMPLETED,
                TimelineItemStatus.FAILED,
                TimelineItemStatus.INTERRUPTED,
            }
        ),
        TimelineItemStatus.INTERRUPTED: frozenset(
            {
                TimelineItemStatus.INTERRUPTED,
                TimelineItemStatus.COMPLETED,
                TimelineItemStatus.FAILED,
            }
        ),
        TimelineItemStatus.COMPLETED: frozenset({TimelineItemStatus.COMPLETED}),
        TimelineItemStatus.FAILED: frozenset({TimelineItemStatus.FAILED}),
    }
)


def can_transition_status(
    current: TimelineItemStatus,
    target: TimelineItemStatus,
) -> bool:
    """Return True when `current -> target` preserves Timeline v4 lifecycle monotonicity.

    Only `interrupted` may be amended in place to `completed` or `failed` by an authoritative
    record close; `completed` and `failed` are strictly monotonic terminal states.
    """
    return target in _ALLOWED_STATUS_TRANSITIONS[current]


class TimelineBodyState(StrEnum):
    """Payload availability state for a timeline item."""

    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    TRUNCATED = "truncated"


def parse_timeline_item_kind(value: object) -> TimelineItemKind:
    if isinstance(value, TimelineItemKind):
        return value
    try:
        return TimelineItemKind(value)
    except (TypeError, ValueError):
        allowed = ", ".join(k.value for k in TimelineItemKind)
        raise ValueError(f"kind must be one of: {allowed}") from None


def parse_timeline_item_status(value: object) -> TimelineItemStatus:
    if isinstance(value, TimelineItemStatus):
        return value
    try:
        return TimelineItemStatus(value)
    except (TypeError, ValueError):
        allowed = ", ".join(s.value for s in TimelineItemStatus)
        raise ValueError(f"status must be one of: {allowed}") from None


def parse_timeline_body_state(value: object) -> TimelineBodyState:
    if isinstance(value, TimelineBodyState):
        return value
    try:
        return TimelineBodyState(value)
    except (TypeError, ValueError):
        allowed = ", ".join(b.value for b in TimelineBodyState)
        raise ValueError(f"body_state must be one of: {allowed}") from None


StrictTimelineItemKind = Annotated[TimelineItemKind, BeforeValidator(parse_timeline_item_kind)]
StrictTimelineItemStatus = Annotated[
    TimelineItemStatus, BeforeValidator(parse_timeline_item_status)
]
StrictTimelineBodyState = Annotated[TimelineBodyState, BeforeValidator(parse_timeline_body_state)]


class TimelineItemMeta(_Wire):
    """Strict validated optional metadata stored in `timeline_items.meta_json`."""

    images: tuple[str, ...] | None = Field(default=None, exclude_if=_omitted)
    image_dimensions: tuple[ImageDimensions | None, ...] | None = Field(
        default=None, exclude_if=_omitted
    )
    markdown_image_dimensions: dict[str, ImageDimensions] | None = Field(
        default=None, exclude_if=_omitted
    )
    image_captions: tuple[str, ...] | None = Field(default=None, exclude_if=_omitted)
    files: tuple[TimelineUploadFile, ...] | None = Field(default=None, exclude_if=_omitted)
    attachments: tuple[AttachmentInfo, ...] | None = Field(default=None, exclude_if=_omitted)
    quote: HostChatQuote | None = Field(default=None, exclude_if=_omitted)
    browser_send_id: BrowserSendId | None = Field(default=None, exclude_if=_omitted)
    delivery: StrictInboxDelivery | None = Field(default=None, exclude_if=_omitted)
    input_origin: str | None = Field(default=None, exclude_if=_omitted)
    input_sender_alias: ConfirmedSeq | None = Field(default=None, exclude_if=_omitted)
    suggestions: tuple[str, ...] | None = Field(default=None, exclude_if=_omitted)
    sdk_calls: tuple[SdkCall, ...] | None = Field(default=None, exclude_if=_omitted)
    reasoning_tokens: Annotated[int, Field(ge=0)] | None = Field(default=None, exclude_if=_omitted)
    tool_name: str | None = Field(default=None, exclude_if=_omitted)
    tool_use_id: str | None = Field(default=None, exclude_if=_omitted)
    tool_is_error: bool | None = Field(default=None, exclude_if=_omitted)
    compact_id: str | None = Field(default=None, exclude_if=_omitted)
    reply_mode: Literal["naive", "prefix", "bridge"] | None = Field(
        default=None, exclude_if=_omitted
    )
    non_human_wake: bool | None = Field(default=None, exclude_if=_omitted)
    explicit_visibility: bool | None = Field(default=None, exclude_if=_omitted)
    harness: StrictHarness | None = Field(default=None, exclude_if=_omitted)
    session_id: str | None = Field(default=None, exclude_if=_omitted)
    provider_turn_id: str | None = Field(default=None, exclude_if=_omitted)
    checkpoint_id: str | None = Field(default=None, exclude_if=_omitted)
    failure_reason: str | None = Field(default=None, exclude_if=_omitted)
    failure_detail: str | None = Field(default=None, exclude_if=_omitted)
    gap_key: str | None = Field(default=None, exclude_if=_omitted)
    source_ref: str | None = Field(default=None, exclude_if=_omitted)


class TimelineItemV4(_Wire):
    """One persisted row of `timeline_items` exposed on HTTP `/timeline` and SSE `/stream`."""

    seq: ConfirmedSeq
    rev: ConfirmedSeq
    item_id: ItemIdText
    turn_id: TurnIdText | None = None
    parent_item_id: ItemIdText | None = None
    kind: StrictTimelineItemKind
    status: StrictTimelineItemStatus
    note_type: NoteTypeKey | None = None
    note_harness: StrictHarness | None = None
    source: str | None = None
    show_timestamp: bool = True
    payload: str
    body_state: StrictTimelineBodyState = TimelineBodyState.AVAILABLE
    created_at: UtcInstant | None = None
    started_at: UtcInstant | None = None
    ended_at: UtcInstant | None = None
    inbox_id: InboxId | None = None
    meta: TimelineItemMeta = Field(default_factory=TimelineItemMeta)

    @model_validator(mode="after")
    def _validate_note_fields(self) -> Self:
        if self.note_type is not None and self.kind is not TimelineItemKind.SYSTEM_NOTE:
            raise ValueError("note_type is only valid when kind is system_note")
        if self.note_harness is not None and (
            self.kind is not TimelineItemKind.SYSTEM_NOTE or self.note_type is None
        ):
            raise ValueError("note_harness requires kind=system_note and a non-null note_type")
        return self


class TimelinePageV4(_Wire):
    """One cursor-sliced page from `GET /api/agents/{agent}/timeline`."""

    head_seq: Seq
    head_rev: Seq
    items: tuple[TimelineItemV4, ...]
    next_before_seq: ConfirmedSeq | None = None
    next_after_seq: Seq | None = None
    active_turn_id: TurnIdText | None = None
    run_status: AttachedRunStatus
    turn_started_at: UtcInstant | None = Field(default=None, exclude_if=_omitted)
    active_turn_inbox_ids: tuple[InboxId, ...] | None = Field(default=None, exclude_if=_omitted)
    server_now: UtcInstant

    @model_validator(mode="after")
    def _validate_cursors(self) -> Self:
        if self.next_before_seq is not None and self.next_after_seq is not None:
            raise ValueError("next_before_seq and next_after_seq are mutually exclusive")
        return self


class ItemUpsertFrame(_Wire):
    """Durable insert/update/terminal overwrite or reconnect catch-up frame."""

    type: Literal["item_upsert"] = "item_upsert"
    rev: ConfirmedSeq
    item: TimelineItemV4
    delta_seq: Annotated[int, Field(ge=0)] | None = None
    # A replay sends multiple bounded frames. Apply them together at its run_state.
    replay: Literal[True] | None = Field(default=None, exclude_if=_omitted)

    @model_validator(mode="after")
    def _validate_frame(self) -> Self:
        if self.rev != self.item.rev:
            raise ValueError("item_upsert rev must match item.rev")
        if self.delta_seq is not None and self.item.status is not TimelineItemStatus.STREAMING:
            raise ValueError("delta_seq is only valid while item.status is streaming")
        return self


class ItemDeltaFrame(_Wire):
    """Ephemeral streaming text delta frame keyed by `item_id`, `base_rev`, and `delta_seq`."""

    type: Literal["item_delta"] = "item_delta"
    item_id: ItemIdText
    base_rev: ConfirmedSeq
    delta_seq: Annotated[int, Field(ge=1)]
    delta: str

    @model_validator(mode="after")
    def _validate_size(self) -> Self:
        if len(self.delta.encode("utf-8")) > MAX_ITEM_DELTA_BYTES:
            raise ValueError(f"item_delta exceeds {MAX_ITEM_DELTA_BYTES} UTF-8 bytes")
        return self


type ResyncReason = Literal["cursor_ahead", "cursor_behind", "slow_consumer"]


class ResyncFrame(_Wire):
    """Signals that the client must discard streaming buffers and refetch a snapshot page."""

    type: Literal["resync"] = "resync"
    head_seq: Seq
    head_rev: Seq
    reason: ResyncReason


class RunStateFrame(_Wire):
    """Whether the Agent runs, in which turn, and since when. Sent first on every stream, then on
    each change.

    An attached Agent's turn belongs to its own client, so it runs without an `active_turn_id`.
    `turn_started_at` tells a reader whether a queued message was sent before or after the turn
    in progress began; it is absent while the start is not known. `active_turn_inbox_ids`
    names inputs attributed to the live managed turn before its record settles them."""

    type: Literal["run_state"] = "run_state"
    active_turn_id: TurnIdText | None = None
    run_status: AttachedRunStatus
    turn_started_at: UtcInstant | None = Field(default=None, exclude_if=_omitted)
    active_turn_inbox_ids: tuple[InboxId, ...] | None = Field(default=None, exclude_if=_omitted)

    replay_head_rev: Seq | None = Field(default=None, exclude_if=_omitted)
    preview_turn_ids: tuple[TurnIdText, ...] | None = Field(default=None, exclude_if=_omitted)

    @model_validator(mode="after")
    def _validate_turn(self) -> Self:
        if self.active_turn_id is not None and self.run_status != "running":
            raise ValueError("active_turn_id requires run_status=running")
        if self.turn_started_at is not None and self.run_status != "running":
            raise ValueError("turn_started_at requires run_status=running")
        if self.active_turn_inbox_ids is not None and self.active_turn_id is None:
            raise ValueError("active_turn_inbox_ids requires active_turn_id")
        return self


class QuestionsStepsFrame(_Wire):
    """Which questions are open and when the steps last changed. Sent like `RunStateFrame`.

    It names the contents and leaves them out: open questions can be larger than one frame may
    be. A page that holds something else reads them again."""

    type: Literal["questions_steps"] = "questions_steps"
    open_question_ids: list[Annotated[int, Field(ge=1, le=MAX_SEQ)]]
    steps_updated_at: AwareDatetime | None


class FileChangedFrame(_Wire):
    """One of the files the page asked to watch changed, or may have before the watch stood.
    It names the file by its place in the request and leaves the content out."""

    type: Literal["file_changed"] = "file_changed"
    watch: Annotated[int, Field(ge=0)]


type TimelineStreamFrame = Annotated[
    ItemUpsertFrame
    | ItemDeltaFrame
    | ResyncFrame
    | RunStateFrame
    | QuestionsStepsFrame
    | FileChangedFrame,
    Field(discriminator="type"),
]
