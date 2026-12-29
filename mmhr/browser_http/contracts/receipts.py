from __future__ import annotations

from typing import Annotated, Literal

from pydantic import UUID7, BaseModel, ConfigDict, Field

from base.api_contracts.conversation.chat.live_chat import ChatViewState, LiveTurnID
from base.api_contracts.runtime.events import MAX_SEQ

type InboxId = Annotated[int, Field(gt=0, le=MAX_SEQ)]


class _ReceiptWire(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class AppliedAt(_ReceiptWire):
    """Which Host applied a write, and its change count after it: the Agent list of that Host
    shows the write once its `seq` reaches this one."""

    node: str
    seq: int


def not_applied(applied: AppliedAt | None) -> bool:
    return applied is None


class Receipt(_ReceiptWire):
    agent: UUID7
    operation_key: str
    digest: str
    inbox_id: InboxId
    inbox_operation_id: str


class SendReceipt(Receipt):
    inserted: bool


class CompactQueuedReceipt(_ReceiptWire):
    kind: Literal["compact_queued"]
    agent: UUID7
    operation_key: str


class AttachedSendReceipt(SendReceipt):
    attachment_payload: str


class QuestionAnswerReceipt(_ReceiptWire):
    agent: UUID7
    operation_key: str
    inbox_id: InboxId
    applied: AppliedAt | None = Field(default=None, exclude_if=not_applied)


class ChatViewReceipt(_ReceiptWire):
    agent: UUID7
    chat_view: ChatViewState
    applied: AppliedAt | None = Field(default=None, exclude_if=not_applied)


class CancelTurnReceipt(_ReceiptWire):
    agent: UUID7
    turn_id: LiveTurnID
    cancel_requested: bool
