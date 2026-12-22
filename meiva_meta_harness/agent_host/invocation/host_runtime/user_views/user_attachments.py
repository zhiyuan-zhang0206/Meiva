import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

from pydantic import UUID7, BaseModel, ConfigDict, JsonValue, TypeAdapter

from base.api_contracts.conversation.inbox_delivery import StrictInboxDelivery, delivery_argument
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.quote import HostChatQuote, host_chat_payload
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
    HostScopeCheck,
    bridge_home,
)
from meiva_meta_harness.domain.inbox.host_write import (
    DeliveryResult,
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.upload_delivery.host_attachments import (
    AttachmentDiscarded,
    AttachmentIds,
    AttachmentPart,
    AttachmentRequest,
    AttachmentStaged,
    AttachmentWindow,
    chat_attachment_info,
    claim_chat_attachments,
    commit_chat_attachments,
    discard_attachment,
    read_attachment,
    stage_attachment,
)

_VALUES: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])


class AttachmentSend(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    agent: UUID7
    mode: Literal["send"]
    content: str
    operation_key: str
    attachment_ids: AttachmentIds
    quote: HostChatQuote | None = None
    delivery: StrictInboxDelivery | None = None


@dataclass(frozen=True, slots=True)
class AttachedReceipt:
    result: DeliveryResult
    payload: str


class QuoteUnavailableError(LookupError):
    pass


@dataclass(frozen=True, slots=True)
class UserAttachments:
    writes: HostLocalWrites
    principal: OriginPrincipal
    agent: UUID
    workspace: Path | None
    authorize: HostScopeCheck

    async def apply(
        self, raw: bytes, *, check_quote: Callable[[HostChatQuote], Awaitable[bool]]
    ) -> AttachedReceipt | AttachmentWindow | AttachmentStaged | AttachmentDiscarded:
        mode = _VALUES.validate_json(raw).get("mode")
        if mode == "send":
            return await self._send(AttachmentSend.model_validate_json(raw), check_quote)
        query = (
            AttachmentPart.model_validate_json(raw)
            if mode == "stage"
            else AttachmentRequest.model_validate_json(raw)
        )
        return await asyncio.to_thread(self._apply_file, query)

    def _apply_file(
        self, query: AttachmentPart | AttachmentRequest
    ) -> AttachmentWindow | AttachmentStaged | AttachmentDiscarded:
        if query.agent != self.agent:
            raise ValueError("user attachment targets a different Agent")
        with self.writes.local_turn_transaction(
            self.agent, write=query.mode != "read", authorize=self.authorize
        ) as (conn, _):
            if isinstance(query, AttachmentPart):
                return AttachmentStaged(received=stage_attachment(conn, query))
            if query.mode == "discard":
                discard_attachment(conn, query.id)
                return AttachmentDiscarded()
            return read_attachment(conn, query)

    async def _send(
        self, message: AttachmentSend, check_quote: Callable[[HostChatQuote], Awaitable[bool]]
    ) -> AttachedReceipt:
        if message.agent != self.agent or not message.attachment_ids:
            raise ValueError("user attachment send requires the granted Agent and files")
        if len(message.attachment_ids) != len(set(message.attachment_ids)):
            raise ValueError("user attachment send requires distinct files")
        workspace = self.workspace
        payload = await asyncio.to_thread(self._payload, message)
        request = InboundRequest(
            self.agent,
            self.principal,
            OperationKey(message.operation_key),
            InboxKind.USER,
            message.content,
            payload,
            **delivery_argument(message.delivery),
        )
        if message.quote is not None:
            original = await asyncio.to_thread(
                self.writes.peer_inbound_receipt, request, commit=False, authorize=self.authorize
            )
            if original is not None:
                return AttachedReceipt(original, payload)
            if not await check_quote(message.quote):
                raise QuoteUnavailableError("The quoted message is unavailable")

        def assign(conn: Connection) -> None:
            if workspace is not None:
                commit_chat_attachments(conn, workspace, message.attachment_ids)
            elif bridge_home(conn):
                _ = claim_chat_attachments(conn, message.attachment_ids)
            else:
                raise OSError("workspace is unavailable")

        result = await asyncio.to_thread(
            self.writes.peer_inbound_receipt,
            request,
            commit=True,
            authorize=self.authorize,
            before_commit=assign,
        )
        if result is None:
            raise NotCurrentHostError("user send returned no committed receipt")
        return AttachedReceipt(result, payload)

    def _payload(self, message: AttachmentSend) -> str:
        with self.writes.local_turn_transaction(
            self.agent, write=False, authorize=self.authorize
        ) as (conn, _):
            if self.workspace is None and not bridge_home(conn):
                raise OSError("workspace is unavailable")
            files = chat_attachment_info(conn, message.attachment_ids)
        payload = host_chat_payload(message.quote, [file.model_dump(mode="json") for file in files])
        if payload is None:
            raise ValueError("An attachment send requires a payload")
        return payload
