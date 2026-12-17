from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from base.agents.inbox.host_write import (
    AgentFrozenError,
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
    StaleHostRouteError,
    UnprovenFutureHostError,
)
from base.agents.incarnation.identity import parse_agent_uuid
from base.cluster.authority.peer_contract.trust import PeerContractError
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.net.peer_exchange import post_peer_bytes
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites

from .listener import PeerRoute

HOST_DELIVER_PATH = "/host-local/host-deliver"
MAX_HOST_DELIVER_BYTES = 256 * 1024
_MAX_REPLY_BYTES = 16 * 1024
_JSON = "application/json"


class HostDeliverEnvelope(BaseModel):
    """One delivery from a cluster member to an Agent this node hosts.

    The peer listener has already checked the cluster token; this node checks that `sender_node`
    is another active member and that it hosts `target_agent` itself.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    sender_node: str
    target_agent: str
    sender_principal: str
    operation_key: str
    kind: str
    content: str
    payload_json: str | None = None


def _error_json(message: str) -> bytes:
    return json.dumps({"error": message}, separators=(",", ":")).encode("utf-8")


def _sender_is_member(writes: HostLocalWrites, sender_node: str, *, local_node: str) -> bool:
    if sender_node == local_node:
        return False
    try:
        _ = writes.read_membership_snapshot().require_active(sender_node)
    except (PeerContractError, ValueError, NotCurrentHostError):
        return False
    return True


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
        return 403, _error_json("host-deliver sender is not another active cluster member"), _JSON
    try:
        _, place, _ = writes.read_route_snapshot(target_uuid)
    except NotCurrentHostError:
        return 404, _error_json("target agent is not owned locally"), _JSON
    if place.host_node != local_node:
        return 409, _error_json("target agent is owned by another node"), _JSON
    try:
        request = InboundRequest(
            target_uuid,
            place.generation,
            OriginPrincipal(env.sender_principal),
            OperationKey(env.operation_key),
            env.kind,
            env.content,
            env.payload_json,
        )
    except ValueError:
        return 400, _error_json("invalid host-deliver inbound fields"), _JSON
    try:
        accepted = writes.accept(request)
    except PrincipalNotAuthorizedError:
        return 403, _error_json("sender principal is not authorized"), _JSON
    except (
        OperationKeyConflictError,
        NotCurrentHostError,
        AgentFrozenError,
        StaleHostRouteError,
        UnprovenFutureHostError,
    ):
        return 409, _error_json("target agent delivery conflict or ownership changed"), _JSON
    reply = {
        "delivered": True,
        "inbox_id": accepted.receipt.inbox_id,
        "generation": accepted.receipt.generation,
        "host": local_node,
    }
    return 200, json.dumps(reply, separators=(",", ":")).encode("utf-8"), _JSON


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
    ) -> dict[str, object]:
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
        )
        payload_bytes = envelope.model_dump_json().encode("utf-8")
        if len(payload_bytes) > MAX_HOST_DELIVER_BYTES:
            raise ValueError("host-deliver request exceeds maximum size")
        reply_bytes = await post_peer_bytes(
            self.client,
            url,
            payload_bytes,
            limit=_MAX_REPLY_BYTES,
            bearer_token=self.bearer_token,
            peer_host=self.local_node,
        )
        parsed = object_of(json.loads, reply_bytes.decode("utf-8"))
        if not is_object_dict(parsed):
            raise ValueError("host-deliver response must be a JSON object")
        return dict(parsed)
