from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    InboundRequest,
    NotCurrentOwnerError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
    StaleOwnerRouteError,
    UnprovenFutureRouteError,
)
from base.agents.incarnation.identity import parse_agent_uuid
from base.cluster.authority.peer_contract.ed25519 import verify_ed25519
from base.cluster.authority.peer_contract.trust import (
    PeerContractError,
    body_digest,
    canonical_json,
    check_signature,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.net.peer_exchange import post_peer_bytes
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites

from .listener import PeerRoute

HOST_DELIVER_PATH = "/owner-local/host-deliver"
MAX_HOST_DELIVER_BYTES = 256 * 1024
_MAX_CLOCK_SKEW_MS = 300_000
_MAX_REPLY_BYTES = 16 * 1024
_HOST_DELIVER_DOMAIN = "meiva.host-deliver.v1"
_JSON = "application/json"


class HostDeliverEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    sender_node: str
    target_agent: str
    sender_principal: str
    operation_key: str
    kind: str
    content: str
    payload_json: str | None = None
    timestamp_ms: int
    signature_hex: str


def _payload_digest(
    *,
    target_agent: str,
    sender_principal: str,
    operation_key: str,
    kind: str,
    content: str,
    payload_json: str | None,
) -> str:
    return body_digest(
        canonical_json(
            {
                "target_agent": target_agent,
                "sender_principal": sender_principal,
                "operation_key": operation_key,
                "kind": kind,
                "content": content,
                "payload_json": payload_json,
            }
        )
    )


def _signing_bytes(
    cluster_id: str,
    sender_node: str,
    target_node: str,
    timestamp_ms: int,
    body_digest_hex: str,
) -> bytes:
    return canonical_json(
        {
            "domain": _HOST_DELIVER_DOMAIN,
            "cluster": cluster_id,
            "sender_node": sender_node,
            "target_node": target_node,
            "timestamp_ms": timestamp_ms,
            "body": body_digest_hex,
        }
    )


def _error_json(message: str) -> bytes:
    return json.dumps({"error": message}, separators=(",", ":")).encode("utf-8")


def _verify_envelope_trust(
    writes: OwnerLocalWrites,
    env: HostDeliverEnvelope,
    *,
    cluster_id: str,
    local_node: str,
) -> bool:
    try:
        trust = writes.read_membership_snapshot()
        if trust.cluster_id != cluster_id:
            return False
        sender_key = trust.require_active(env.sender_node)
        digest_hex = _payload_digest(
            target_agent=env.target_agent,
            sender_principal=env.sender_principal,
            operation_key=env.operation_key,
            kind=env.kind,
            content=env.content,
            payload_json=env.payload_json,
        )
        signed = _signing_bytes(
            cluster_id, env.sender_node, local_node, env.timestamp_ms, digest_hex
        )
        check_signature(verify_ed25519, sender_key, signed, bytes.fromhex(env.signature_hex))
    except (PeerContractError, ValueError, NotCurrentOwnerError):
        return False
    return True


def _handle_host_deliver_sync(
    raw: bytes,
    writes: OwnerLocalWrites,
    clock: Callable[[], datetime],
    *,
    cluster_id: str,
    local_node: str,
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
    now_ms = int(clock().timestamp() * 1000)
    if abs(now_ms - env.timestamp_ms) > _MAX_CLOCK_SKEW_MS:
        return 403, _error_json("host-deliver timestamp outside allowed clock skew"), _JSON
    if not _verify_envelope_trust(writes, env, cluster_id=cluster_id, local_node=local_node):
        return 403, _error_json("host-deliver signature or node trust rejected"), _JSON
    try:
        _, place, _ = writes.read_route_snapshot(target_uuid)
    except NotCurrentOwnerError:
        return 404, _error_json("target agent is not owned locally"), _JSON
    if place.owner_node != local_node:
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
        NotCurrentOwnerError,
        AgentFrozenError,
        StaleOwnerRouteError,
        UnprovenFutureRouteError,
    ):
        return 409, _error_json("target agent delivery conflict or ownership changed"), _JSON
    reply = {
        "delivered": True,
        "inbox_id": accepted.receipt.inbox_id,
        "generation": accepted.receipt.generation,
        "host": local_node,
    }
    return 200, json.dumps(reply, separators=(",", ":")).encode("utf-8"), _JSON


def host_deliver_peer_route(
    writes: OwnerLocalWrites,
    clock: Callable[[], datetime],
    *,
    cluster_id: str,
    local_node: str,
) -> PeerRoute:
    async def handle(raw: bytes) -> tuple[int, bytes, str]:
        return await asyncio.to_thread(
            _handle_host_deliver_sync,
            raw,
            writes,
            clock,
            cluster_id=cluster_id,
            local_node=local_node,
        )

    return PeerRoute(HOST_DELIVER_PATH, handle, MAX_HOST_DELIVER_BYTES)


@dataclass(frozen=True, slots=True)
class HostDeliverClient:
    client: httpx.AsyncClient
    endpoints: Mapping[str, httpx.URL]
    resolve_endpoint: Callable[[httpx.URL], Awaitable[httpx.URL]]
    sign: Callable[[bytes], bytes]
    clock: Callable[[], datetime]
    cluster_id: str
    local_node: str
    bearer_token: str | None = None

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
        target_str = str(target_agent)
        timestamp_ms = int(self.clock().timestamp() * 1000)
        digest_hex = _payload_digest(
            target_agent=target_str,
            sender_principal=sender_principal,
            operation_key=operation_key,
            kind=kind,
            content=content,
            payload_json=payload_json,
        )
        signature = self.sign(
            _signing_bytes(self.cluster_id, self.local_node, target_node, timestamp_ms, digest_hex)
        )
        envelope = HostDeliverEnvelope(
            sender_node=self.local_node,
            target_agent=target_str,
            sender_principal=sender_principal,
            operation_key=operation_key,
            kind=kind,
            content=content,
            payload_json=payload_json,
            timestamp_ms=timestamp_ms,
            signature_hex=signature.hex(),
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
