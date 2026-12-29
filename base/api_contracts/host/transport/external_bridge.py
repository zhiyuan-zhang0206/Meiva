"""Shared contracts for the independently authenticated Bridge transport."""

from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Literal

from pydantic import UUID7, BaseModel, ConfigDict, Field, StringConstraints, field_validator

from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.harness.arp.events import TaggedArpEvent
from base.api_contracts.harness.model.reasoning_effort import EFFORT_VOCAB
from base.api_contracts.harness.values import (
    MAX_UPLOAD_BYTES,
    AttachedRunStatus,
    AttachmentId,
    AttachmentInfo,
    TimelineItem,
)
from base.api_contracts.runtime.events import MAX_SEQ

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
    # Where a restarted Bridge reads again: the first provider turn of its session that the Host
    # recorded. No later one is safe, as the timeline may lack an item without a trace.
    read_from_turn_id: NativeKey | None = None


class BridgeAck(BridgeBinding):
    inbox_id: PositiveSeq
    operation_id: NativeKey
    receipt: AdmissionReceipt


class BridgeAckResult(BridgeWire):
    already_acked: bool


class BridgeArp(BridgeWire):
    kind: Literal["arp"] = "arp"
    event: TaggedArpEvent


class BridgeItemRef(BridgeWire):
    provider_turn_id: NativeKey
    provider_item_id: NativeKey


class BridgeProjection(BridgeWire):
    kind: Literal["projection"] = "projection"
    provider_turn_id: NativeKey
    provider_item_id: NativeKey
    # The item that this one stands behind in the order of the model's context, or None for the first
    # that the Bridge read. The Host places an item by it: updates of earlier items arrive in between,
    # and times can be equal.
    follows: BridgeItemRef | None
    item: TimelineItem
    # The id that the CLI's record carries for a user message: what the Host matches an Inbox row by.
    input_key: NativeKey | None = Field(default=None, exclude_if=_unset)
    # The call that a tool output belongs to. Other outputs can stand between the two.
    output_of: BridgeItemRef | None = Field(default=None, exclude_if=_unset)

    @property
    def ref(self) -> BridgeItemRef:
        return BridgeItemRef(
            provider_turn_id=self.provider_turn_id, provider_item_id=self.provider_item_id
        )


type BackgroundItemKind = Literal["command", "agent", "turn", "cron", "wakeup", "schedule"]


class BridgeBackgroundItem(BridgeWire):
    kind: BackgroundItemKind
    description: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    until: Annotated[float, Field(allow_inf_nan=False)] | None = None
    item_id: Annotated[str, StringConstraints(min_length=1, max_length=256)] | None = None
    started_at: Annotated[float, Field(allow_inf_nan=False)] | None = None
    scheduled_at: Annotated[float, Field(allow_inf_nan=False)] | None = None
    cron_expr: Annotated[str, StringConstraints(max_length=1024)] | None = None
    timezone: Annotated[str, StringConstraints(max_length=128)] | None = None
    working: bool = False
    # The `item_id` of the sub-session that started this; None is the session itself.
    parent_id: Annotated[str, StringConstraints(min_length=1, max_length=256)] | None = None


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


type BridgePayload = Annotated[
    BridgeArp | BridgeProjection | BridgeStatus,
    Field(discriminator="kind"),
]


class BridgeEvents(BridgeBinding):
    """What the Bridge read. Applying a payload twice leaves the Host as applying it once."""

    # Where the session's CLI keeps its records: the Host reads the session's model calls there.
    record_home: Path
    events: Annotated[list[BridgePayload], Field(min_length=1, max_length=MAX_BRIDGE_BATCH)]

    @field_validator("record_home")
    @classmethod
    def _absolute_home(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("record_home must be absolute")
        return value


class BridgeHint(BridgeWire):
    event_type: Literal["inbox_hint"] = INBOX_HINT
    binding_id: BindingId
    inbox_watermark: Watermark
