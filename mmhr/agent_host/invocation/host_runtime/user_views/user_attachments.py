import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

from pydantic import UUID7, BaseModel, ConfigDict, JsonValue, TypeAdapter

from base.api_contracts.conversation.inbox.inbox_delivery import (
    StrictInboxDelivery,
    delivery_argument,
)
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.conversation.inbox.quote import HostChatQuote, host_chat_payload
from mmhr.agent_host.invocation.host_local import (
    HostLocalWrites,
)
from mmhr.agent_host.invocation.hosted.rows import Runner
from mmhr.domain.inbox.host_write import (
    DeliveryResult,
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OriginPrincipal,
)
from mmhr.domain.upload_delivery.host_attachments import (
    AttachmentDiscarded,
    AttachmentIds,
    AttachmentPart,
    AttachmentRequest,
    AttachmentStaged,
    AttachmentUnavailableError,
    AttachmentWindow,
    StoredFile,
    UnavailableAttachment,
    attachment_info,
    claim_chat_attachments,
    copy_to_workspace,
    discard_attachment,
    read_attachment,
    read_stored,
    stage_attachment,
    stored_file,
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
        with self.writes.local_turn_transaction(self.agent, write=query.mode != "read") as (
            conn,
            _,
        ):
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
        files = await asyncio.to_thread(self._files, message.attachment_ids)
        infos = [attachment_info(file).model_dump(mode="json") for file in files]
        payload = host_chat_payload(message.quote, infos)
        if payload is None:
            raise ValueError("An attachment send requires a payload")
        request = InboundRequest(
            self.agent,
            self.principal,
            OperationKey(message.operation_key),
            InboxKind.USER,
            message.content,
            payload,
            **delivery_argument(message.delivery),
        )
        original = await asyncio.to_thread(self.writes.peer_inbound_receipt, request, commit=False)
        if original is not None:
            return AttachedReceipt(original, payload)
        if message.quote is not None and not await check_quote(message.quote):
            raise QuoteUnavailableError("The quoted message is unavailable")
        if workspace is not None:
            await asyncio.to_thread(copy_to_workspace, workspace, files, self._read)

        def assign(conn: Connection) -> None:
            if (
                workspace is None
                and self.writes.require_active(self.agent).runner is not Runner.BRIDGE
            ):
                raise OSError("workspace is unavailable")
            claim_chat_attachments(conn, files)

        result = await asyncio.to_thread(
            self.writes.peer_inbound_receipt, request, commit=True, before_commit=assign
        )
        if result is None:
            raise NotCurrentHostError("user send returned no committed receipt")
        return AttachedReceipt(result, payload)

    def _files(self, ids: AttachmentIds) -> tuple[StoredFile, ...]:
        with self.writes.local_turn_transaction(self.agent, write=False) as (conn, hosted):
            if self.workspace is None and hosted.runner is not Runner.BRIDGE:
                raise OSError("workspace is unavailable")
            files: list[StoredFile] = []
            unavailable: list[UnavailableAttachment] = []
            for file_id in ids:
                try:
                    files.append(stored_file(conn, file_id))
                except AttachmentUnavailableError as error:
                    unavailable.extend(error.items)
            if unavailable:
                raise AttachmentUnavailableError(tuple(unavailable))
            return tuple(files)

    def _read(self, file: StoredFile, offset: int) -> bytes:
        with self.writes.local_turn_transaction(self.agent, write=False) as (conn, _):
            return read_stored(conn, file, offset)
