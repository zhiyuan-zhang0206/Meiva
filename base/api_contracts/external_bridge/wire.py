"""Shared contracts for the independently authenticated Bridge transport."""

from typing import Annotated, Literal

from pydantic import UUID7, BaseModel, ConfigDict, Field, StringConstraints

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.harness.arp.events import TaggedArpEvent
from base.api_contracts.harness.values import AttachedRunStatus, TimelineItem
from base.api_contracts.runtime_event import MAX_SEQ

PAIRING_HEADER = "X-Meiva-Client-Pairing"
INBOX_HINT = "inbox_hint"
BRIDGE_PULL = "/bridge/v1/inbox/pull"
BRIDGE_ACK = "/bridge/v1/inbox/ack"
BRIDGE_EVENTS = "/bridge/v1/events"
BRIDGE_HINTS = "/bridge/v1/hints"
MAX_BRIDGE_BODY_BYTES = 16 * 1024 * 1024
MAX_BRIDGE_BATCH = 100
MAX_BRIDGE_BACKGROUND_ITEMS = 256

type Provider = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
type NativeKey = Annotated[
    str, StringConstraints(min_length=1, max_length=256, pattern=r"^[ -~]+$")
]
type BindingId = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
type PositiveSeq = Annotated[int, Field(ge=1, le=MAX_SEQ)]
type Watermark = Annotated[int, Field(ge=0, le=MAX_SEQ)]


def _unset(value: object) -> bool:
    return value is None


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


class BridgePull(BridgeBinding):
    cursor: Watermark = 0
    limit: Annotated[int, Field(ge=1, le=MAX_BRIDGE_BATCH)] = MAX_BRIDGE_BATCH


class BridgeInboxItem(BridgeWire):
    inbox_id: PositiveSeq
    operation_id: NativeKey
    content: str
    delivery_mode: InboxDelivery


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


type BridgePayload = Annotated[
    BridgeArp | BridgeProjection | BridgeProjectionReset | BridgeStatus, Field(discriminator="kind")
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
    event_watermark: Watermark
