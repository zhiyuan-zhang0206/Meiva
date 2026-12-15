import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

from pydantic import UUID7, BaseModel, ConfigDict, JsonValue, TypeAdapter

from base.agents.inbox.owner_write import (
    DeliveryResult,
    InboundRequest,
    NotCurrentOwnerError,
    OperationKey,
    OriginPrincipal,
)
from base.agents.messages.quote import OwnerChatQuote, owner_chat_payload
from base.agents.upload_delivery.owner_attachments import (
    AttachmentIds,
    AttachmentPart,
    AttachmentRequest,
    AttachmentWindow,
    chat_attachment_info,
    commit_chat_attachments,
    discard_attachment,
    read_attachment,
    stage_attachment,
)
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerScopeCheck

_VALUES: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])


class _Send(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    agent: UUID7
    mode: Literal["send"]
    content: str
    operation_key: str
    attachment_ids: AttachmentIds
    quote: OwnerChatQuote | None = None


class _Staged(BaseModel):
    received: int


class _Discarded(BaseModel):
    discarded: Literal[True] = True


@dataclass(frozen=True, slots=True)
class AttachedReceipt:
    result: DeliveryResult
    payload: str


class QuoteUnavailableError(LookupError):
    pass


@dataclass(frozen=True, slots=True)
class OperatorAttachments:
    writes: OwnerLocalWrites
    principal: OriginPrincipal
    agent: UUID
    generation: int
    workspace: Path | None
    authorize: OwnerScopeCheck

    async def apply(
        self, raw: bytes, *, check_quote: Callable[[OwnerChatQuote], Awaitable[bool]]
    ) -> AttachedReceipt | AttachmentWindow | _Staged | _Discarded:
        mode = _VALUES.validate_json(raw).get("mode")
        if mode == "send":
            return await self._send(_Send.model_validate_json(raw), check_quote)
        query = (
            AttachmentPart.model_validate_json(raw)
            if mode == "stage"
            else AttachmentRequest.model_validate_json(raw)
        )
        return await asyncio.to_thread(self._apply_file, query)

    def _apply_file(
        self, query: AttachmentPart | AttachmentRequest
    ) -> AttachmentWindow | _Staged | _Discarded:
        if query.agent != self.agent:
            raise ValueError("operator attachment targets a different Agent")
        with self.writes.local_turn_transaction(
            self.agent, write=query.mode != "read", authorize=self.authorize
        ) as (conn, _):
            if isinstance(query, AttachmentPart):
                return _Staged(received=stage_attachment(conn, self.generation, query))
            if query.mode == "discard":
                discard_attachment(conn, self.generation, query.id)
                return _Discarded()
            return read_attachment(conn, self.generation, query)

    async def _send(
        self, message: _Send, check_quote: Callable[[OwnerChatQuote], Awaitable[bool]]
    ) -> AttachedReceipt:
        if message.agent != self.agent or not message.attachment_ids:
            raise ValueError("operator attachment send requires the granted Agent and files")
        if len(message.attachment_ids) != len(set(message.attachment_ids)):
            raise ValueError("operator attachment send requires distinct files")
        workspace = self.workspace
        if workspace is None:
            raise OSError("workspace is unavailable")
        payload = await asyncio.to_thread(self._payload, message)
        request = InboundRequest(
            self.agent,
            self.generation,
            self.principal,
            OperationKey(message.operation_key),
            "chat",
            message.content,
            payload,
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
            commit_chat_attachments(conn, self.generation, workspace, message.attachment_ids)

        result = await asyncio.to_thread(
            self.writes.peer_inbound_receipt,
            request,
            commit=True,
            authorize=self.authorize,
            before_commit=assign,
        )
        if result is None:
            raise NotCurrentOwnerError("operator send returned no committed receipt")
        return AttachedReceipt(result, payload)

    def _payload(self, message: _Send) -> str:
        with self.writes.local_turn_transaction(
            self.agent, write=False, authorize=self.authorize
        ) as (conn, _):
            files = chat_attachment_info(conn, self.generation, message.attachment_ids)
        payload = owner_chat_payload(
            message.quote, [file.model_dump(mode="json") for file in files]
        )
        if payload is None:
            raise ValueError("An attachment send requires a payload")
        return payload
