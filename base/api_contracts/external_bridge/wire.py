"""Shared contracts for the independently authenticated Bridge transport."""

from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Literal

from pydantic import UUID7, BaseModel, ConfigDict, Field, StringConstraints, field_validator

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.harness.arp.events import TaggedArpEvent
from base.api_contracts.harness.model.reasoning_effort import EFFORT_VOCAB
from base.api_contracts.harness.values import (
    MAX_UPLOAD_BYTES,
    AttachedRunStatus,
    AttachmentId,
    AttachmentInfo,
    TimelineItem,
)
from base.api_contracts.runtime_event import MAX_SEQ

INBOX_HINT = "inbox_hint"
BRIDGE_BINDINGS = "/bridge/v1/bindings"
BRIDGE_PULL = "/bridge/v1/inbox/pull"
BRIDGE_ACK = "/bridge/v1/inbox/ack"
BRIDGE_EVENTS = "/bridge/v1/events"
BRIDGE_HINTS = "/bridge/v1/hints"
BRIDGE_ATTACHMENT_READ = "/bridge/v1/attachments/read"
BRIDGE_ATTACHMENT_NOTICE_HEADER = "Files attached to the user's message:"
MAX_BRIDGE_BODY_BYTES = 16 * 1024 * 1024
MAX_BRIDGE_BATCH = 100
MAX_BRIDGE_BACKGROUND_ITEMS = 256

type Provider = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
type NativeKey = Annotated[
    str, StringConstraints(min_length=1, max_length=256, pattern=r"^[ -~]+$")
]
type BindingId = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
type AttachmentDigest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
type PositiveSeq = Annotated[int, Field(ge=1, le=MAX_SEQ)]
type Watermark = Annotated[int, Field(ge=0, le=MAX_SEQ)]


def format_staged_attachment_notice(entries: Sequence[tuple[str, str, str]]) -> str:
    """Render staged local attachment paths as a prompt notice."""
    lines = [f"- {path} ({name}, {content_type})" for path, name, content_type in entries]
    return f"{BRIDGE_ATTACHMENT_NOTICE_HEADER}\n" + "\n".join(lines)


def strip_staged_attachment_notice(text: str) -> tuple[str, bool]:
    """Strip a trailing Bridge-appended attachment notice and report whether one was found."""
    stripped = text.strip()
    if stripped == BRIDGE_ATTACHMENT_NOTICE_HEADER or stripped.startswith(
        f"{BRIDGE_ATTACHMENT_NOTICE_HEADER}\n"
    ):
        return "", True
    for separator in ("\n\n", "\n"):
        marker = f"{separator}{BRIDGE_ATTACHMENT_NOTICE_HEADER}\n"
        idx = text.rfind(marker)
        if idx != -1:
            return text[:idx].strip(), True
    return stripped, False


def _unset(value: object) -> bool:
    return value is None


def _empty(value: object) -> bool:
    return not value


class BridgeWire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class AdmissionReceipt(BridgeWire):
    """Evidence that a provider admitted one native input."""

    provider: Provider
    native_key: NativeKey


class BridgeBinding(BridgeWire):
    agent_uuid: UUID7
    binding_id: BindingId
    generation: PositiveSeq
    provider: Provider
    native_session_id: NativeKey


class BridgeBindings(BridgeWire):
    """Every session this Host has an Agent for; the Bridge serves exactly these."""

    bindings: list[BridgeBinding]


class BridgePull(BridgeBinding):
    cursor: Watermark = 0
    limit: Annotated[int, Field(ge=1, le=MAX_BRIDGE_BATCH)] = MAX_BRIDGE_BATCH


class BridgeInboxItem(BridgeWire):
    inbox_id: PositiveSeq
    operation_id: NativeKey
    content: str
    delivery_mode: InboxDelivery
    attachments: tuple[AttachmentInfo, ...] = Field(default=(), exclude_if=_empty)


class BridgeAttachmentRead(BridgeBinding):
    inbox_id: PositiveSeq
    attachment_id: AttachmentId
    offset: Annotated[int, Field(ge=0, le=MAX_UPLOAD_BYTES)] = 0


class BridgeAttachmentWindow(AttachmentInfo):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    sha256: AttachmentDigest
    data: str
    next_offset: int | None


class BridgePage(BridgeWire):
    items: Annotated[list[BridgeInboxItem], Field(max_length=MAX_BRIDGE_BATCH)]
    next_cursor: PositiveSeq | None


class BridgeAck(BridgeBinding):
    inbox_id: PositiveSeq
    operation_id: NativeKey
    content: str
    receipt: AdmissionReceipt


class BridgeAckResult(BridgeWire):
    already_acked: bool


class BridgeArp(BridgeWire):
    kind: Literal["arp"] = "arp"
    event: TaggedArpEvent


class BridgeProjection(BridgeWire):
    kind: Literal["projection"] = "projection"
    provider_turn_id: NativeKey
    provider_item_id: NativeKey
    position: PositiveSeq
    item: TimelineItem


class BridgeProjectionReset(BridgeWire):
    kind: Literal["projection_reset"] = "projection_reset"


type BackgroundItemKind = Literal["command", "agent", "turn", "cron", "wakeup", "schedule"]


class BridgeBackgroundItem(BridgeWire):
    kind: BackgroundItemKind
    description: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    until: Annotated[float, Field(allow_inf_nan=False)] | None = None
    item_id: Annotated[str, StringConstraints(min_length=1, max_length=256)] | None = None
    started_at: Annotated[float, Field(allow_inf_nan=False)] | None = None
    active_workers_count: Annotated[int, Field(ge=0)] = 0
    scheduled_at: Annotated[float, Field(allow_inf_nan=False)] | None = None
    working: bool = False
    has_live_schedule: bool = False
    has_live_background: bool = False
    active_descendants_count: Annotated[int, Field(ge=0)] = 0


class BridgeStatus(BridgeWire):
    kind: Literal["status"] = "status"
    status: AttachedRunStatus
    working: bool | None = Field(default=None, exclude_if=_unset)
    background_items: (
        Annotated[list[BridgeBackgroundItem], Field(max_length=MAX_BRIDGE_BACKGROUND_ITEMS)] | None
    ) = None
    model: Annotated[str, StringConstraints(min_length=1, max_length=256, pattern=r"\S")] | None = (
        Field(default=None, exclude_if=_unset)
    )
    reasoning_effort: (
        Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"\S")] | None
    ) = Field(default=None, exclude_if=_unset)

    @field_validator("reasoning_effort")
    @classmethod
    def _validate_reasoning_effort(cls, value: str | None) -> str | None:
        if value is not None and value not in EFFORT_VOCAB:
            raise ValueError(f"Unknown reasoning effort: {value!r}")
        return value


class BridgeUsage(BridgeWire):
    kind: Literal["usage"] = "usage"
    call_id: NativeKey
    occurred_at: Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"\S")]
    model: Annotated[str, StringConstraints(min_length=1, max_length=256, pattern=r"\S")] | None = (
        None
    )
    input_tokens: Annotated[int, Field(ge=0)]
    output_tokens: Annotated[int, Field(ge=0)]
    cache_read_tokens: Annotated[int, Field(ge=0)] | None = None
    cache_write_5m: Annotated[int, Field(ge=0)] = 0
    cache_write_1h: Annotated[int, Field(ge=0)] = 0
    cache_write_30m: Annotated[int, Field(ge=0)] = 0
    reasoning_tokens: Annotated[int, Field(ge=0)] = 0
    has_tokens: bool = True

    @field_validator("occurred_at")
    @classmethod
    def _validate_occurred_at(cls, value: str) -> str:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError("Bridge usage occurred_at must include a timezone offset")
        return value


type BridgePayload = Annotated[
    BridgeArp | BridgeProjection | BridgeProjectionReset | BridgeStatus | BridgeUsage,
    Field(discriminator="kind"),
]


class BridgeEvent(BridgeWire):
    binding_id: BindingId
    generation: PositiveSeq
    event_id: NativeKey
    seq: PositiveSeq
    payload: BridgePayload


class BridgeEvents(BridgeBinding):
    events: Annotated[list[BridgeEvent], Field(min_length=1, max_length=MAX_BRIDGE_BATCH)]


class BridgeWatermark(BridgeWire):
    watermark: Watermark


class BridgeHint(BridgeWire):
    event_type: Literal["inbox_hint"] = INBOX_HINT
    binding_id: BindingId
    generation: PositiveSeq
    inbox_watermark: Watermark
    unread: Annotated[int, Field(ge=0)]
    event_watermark: Watermark
