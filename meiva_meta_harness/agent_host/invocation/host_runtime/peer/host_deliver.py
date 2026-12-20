from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from base.api_contracts.conversation.inbox_delivery import (
    InboxDelivery,
    StrictInboxDelivery,
    delivery_argument,
)
from base.api_contracts.identity import parse_agent_uuid
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    NotCurrentHostError,
    NotHomeError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
)
from meiva_meta_harness.host.net.peer_exchange import (
    NOT_HOME_STATUS,
    PeerErrorReply,
    PeerHTTPStatusError,
    PeerNotHomeReply,
    post_peer_bytes,
)

from .listener import PeerRoute

HOST_DELIVER_PATH = "/host-local/host-deliver"
MAX_HOST_DELIVER_BYTES = 256 * 1024
_MAX_REPLY_BYTES = 16 * 1024
_JSON = "application/json"


class HostDeliverReply(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    delivered: Literal[True]
    inbox_id: Annotated[int, Field(gt=0)]
    host: str


class HostDeliverEnvelope(BaseModel):
    """One delivery from a cluster member to an Agent this node hosts.

    The peer listener has already checked the cluster token; this node checks that `sender_node`
    is another known cluster host and that it hosts `target_agent` itself.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    sender_node: str
    target_agent: str
    sender_principal: str
    operation_key: str
    kind: str
    content: str
    payload_json: str | None = None
    delivery: StrictInboxDelivery | None = None


def _error_json(message: str) -> bytes:
    return PeerErrorReply(error=message).model_dump_json().encode("utf-8")


def _sender_is_member(writes: HostLocalWrites, sender_node: str, *, local_node: str) -> bool:
    return sender_node != local_node and writes.is_known_host(sender_node)


def _handle_host_deliver_sync(
    raw: bytes, writes: HostLocalWrites, *, local_node: str
) -> tuple[int, bytes, str]:
    if len(raw) > MAX_HOST_DELIVER_BYTES:
        return 400, _error_json("host-deliver request exceeds maximum size"), _JSON
    try:
        env = HostDeliverEnvelope.model_validate_json(raw)
    except ValidationError:
        return 400, _error_json("invalid host-deliver envelope"), _JSON
    try:
        target_uuid = parse_agent_uuid(env.target_agent)
    except ValueError:
        return 400, _error_json("invalid target_agent UUID"), _JSON
    if not _sender_is_member(writes, env.sender_node, local_node=local_node):
        return 403, _error_json("host-deliver sender is not another known cluster host"), _JSON
    try:
        place = writes.read_route_snapshot(target_uuid)
    except NotCurrentHostError:
        return 404, _error_json("target agent is not owned locally"), _JSON
    if (host_name := place.host_node) != local_node:
        body = PeerNotHomeReply.for_host(host_name).model_dump_json().encode("utf-8")
        return NOT_HOME_STATUS, body, _JSON
    try:
        request = InboundRequest(
            target_uuid,
            OriginPrincipal(env.sender_principal),
            OperationKey(env.operation_key),
            env.kind,
            env.content,
            env.payload_json,
            **delivery_argument(env.delivery),
        )
    except ValueError:
        return 400, _error_json("invalid host-deliver inbound fields"), _JSON
    try:
        accepted = writes.accept(request)
    except PrincipalNotAuthorizedError:
        return 403, _error_json("sender principal is not authorized"), _JSON
    except NotHomeError as exc:
        reply = PeerNotHomeReply.for_host(exc.host)
        return NOT_HOME_STATUS, reply.model_dump_json().encode(), _JSON
    except (OperationKeyConflictError, NotCurrentHostError):
        return 409, _error_json("target agent delivery conflict or ownership changed"), _JSON
    reply = HostDeliverReply(
        delivered=True,
        inbox_id=accepted.receipt.inbox_id,
        host=local_node,
    )
    return 200, reply.model_dump_json().encode("utf-8"), _JSON


def host_deliver_peer_route(writes: HostLocalWrites, *, local_node: str) -> PeerRoute:
    async def handle(raw: bytes) -> tuple[int, bytes, str]:
        return await asyncio.to_thread(
            _handle_host_deliver_sync, raw, writes, local_node=local_node
        )

    return PeerRoute(HOST_DELIVER_PATH, handle, MAX_HOST_DELIVER_BYTES)


@dataclass(frozen=True, slots=True)
class HostDeliverClient:
    client: httpx.AsyncClient
    endpoints: Mapping[str, httpx.URL]
    resolve_endpoint: Callable[[httpx.URL], Awaitable[httpx.URL]]
    local_node: str
    bearer_token: str

    async def deliver(
        self,
        *,
        target_node: str,
        target_agent: UUID,
        sender_principal: str,
        operation_key: str,
        content: str,
        kind: str = "chat",
        payload_json: str | None = None,
        delivery: InboxDelivery | None = None,
    ) -> HostDeliverReply:
        endpoint = self.endpoints.get(target_node)
        if endpoint is None:
            raise ConnectionError(f"target host {target_node!r} has no configured peer endpoint")
        resolved = await self.resolve_endpoint(endpoint)
        url = resolved.copy_with(path=HOST_DELIVER_PATH, query=None, fragment=None)
        envelope = HostDeliverEnvelope(
            sender_node=self.local_node,
            target_agent=str(target_agent),
            sender_principal=sender_principal,
            operation_key=operation_key,
            kind=kind,
            content=content,
            payload_json=payload_json,
            delivery=delivery,
        )
        payload_bytes = envelope.model_dump_json().encode("utf-8")
        if len(payload_bytes) > MAX_HOST_DELIVER_BYTES:
            raise ValueError("host-deliver request exceeds maximum size")
        try:
            reply_bytes = await post_peer_bytes(
                self.client,
                url,
                payload_bytes,
                limit=_MAX_REPLY_BYTES,
                bearer_token=self.bearer_token,
            )
        except PeerHTTPStatusError as exc:
            if exc.status == NOT_HOME_STATUS:
                refusal = PeerNotHomeReply.model_validate_json(exc.body)
                raise NotHomeError(target_agent, refusal.host) from exc
            raise
        reply = HostDeliverReply.model_validate_json(reply_bytes)
        if reply.host != target_node:
            raise ValueError("Host-deliver reply names another host")
        return reply
