from __future__ import annotations

from typing import Annotated, Literal

from pydantic import UUID7, BaseModel, ConfigDict, Field

from ..live_chat import ChatViewState
from ..runtime_event import MAX_SEQ, ConfirmedSeq

type InboxId = Annotated[int, Field(gt=0, le=MAX_SEQ)]


class _ReceiptWire(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class Receipt(_ReceiptWire):
    agent: UUID7
    operation_key: str
    digest: str
    inbox_id: InboxId
    inbox_operation_id: str


class SendReceipt(Receipt):
    inserted: bool


class AttachedSendReceipt(SendReceipt):
    attachment_payload: str


class QuestionAnswerReceipt(_ReceiptWire):
    agent: UUID7
    operation_key: str
    inbox_id: InboxId


class ChatViewReceipt(_ReceiptWire):
    agent: UUID7
    operation_key: str
    chat_view: ChatViewState


class CancelTurnReceipt(_ReceiptWire):
    agent: UUID7
    inbox_id_decimal: ConfirmedSeq
    status: Literal["running", "completed", "failed", "reconciliation_required"]
    cancel_requested: bool
