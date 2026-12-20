from __future__ import annotations

from operator import not_

from pydantic import BaseModel, Field

from base.api_contracts.conversation.user_delivery import UserDeliveryMode
from base.api_contracts.runtime_event import (
    ActiveDraftBlock,
    OpaqueId,
    RuntimeEventV2,
    Seq,
    Timestamp,
)


class TimelineTurnOpening(BaseModel):
    epoch: int
    context_id: OpaqueId
    turn_id: OpaqueId
    seq: Seq
    started_at: Timestamp


class _TimelineWindow(BaseModel):
    head_seq: Seq
    retention_floor: Seq
    scanned_through: Seq
    active_epoch: int | None
    active_context_id: OpaqueId | None
    active_turn_id: OpaqueId | None
    active_turn_started_at: Timestamp | None
    older_before_seq: Seq | None
    fence: list[OpaqueId | None]
    fence_after_seq: Seq | None
    reset_window: bool = False
    quote_eligible: list[Seq]
    items: list[RuntimeEventV2]
    active_drafts: list[ActiveDraftBlock] = Field(default_factory=list)
    turn_openings: list[TimelineTurnOpening] = Field(default_factory=list, exclude_if=not_)
    delivery_mode: UserDeliveryMode = UserDeliveryMode.PREFIX


class TimelinePage(_TimelineWindow):
    server_now: Timestamp
