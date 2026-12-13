import asyncio
from base64 import b64decode, b64encode
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx
from pydantic import BaseModel, ConfigDict

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    NotCurrentOwnerError,
    OperationKeyConflictError,
    PrincipalNotAuthorizedError,
    StaleOwnerRouteError,
    UnprovenFutureRouteError,
)
from base.cluster.authority.peer_contract.trust import PeerContractError
from base.cluster.authority.peer_contract.wire import decode_peer_request, decode_placement_link
from base.daemon.http_transport import RouteHandler

from .agent_message_delivery import AgentMessageDelivery
from .agent_message_wire import AgentMessagePacket

AGENT_MESSAGE_PEER_PATH = "/owner-local/agent-message"
MAX_AGENT_MESSAGE_PACKET_BYTES = 1024 * 1024

_JSON = "application/json"


class _SignedBytes(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    payload: str
    signature: str

    @classmethod
    def encode(cls, payload: bytes, signature: bytes) -> "_SignedBytes":
        return cls(payload=_b64(payload), signature=_b64(signature))

    def decode(self) -> tuple[bytes, bytes]:
        return b64decode(self.payload, validate=True), b64decode(self.signature, validate=True)


class _Packet(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    envelope: _SignedBytes
    body: str
    placement: list[_SignedBytes]


def _b64(raw: bytes) -> str:
    return b64encode(raw).decode("ascii")


def _encode(packet: AgentMessagePacket) -> bytes:
    envelope = packet.envelope
    raw = (
        _Packet(
            envelope=_SignedBytes.encode(envelope.signing_bytes(), envelope.signature),
            body=_b64(packet.body),
            placement=[
                _SignedBytes.encode(link.signing_bytes(), link.signature)
                for link in packet.placement
            ],
        )
        .model_dump_json()
        .encode()
    )
    if len(raw) > MAX_AGENT_MESSAGE_PACKET_BYTES:
        raise PeerContractError("agent message peer packet exceeds the limit")
    return raw


def _decode(raw: bytes) -> AgentMessagePacket:
    if len(raw) > MAX_AGENT_MESSAGE_PACKET_BYTES:
        raise PeerContractError("agent message peer packet exceeds the limit")
    try:
        packet = _Packet.model_validate_json(raw)
        return AgentMessagePacket(
            decode_peer_request(*packet.envelope.decode()),
            b64decode(packet.body, validate=True),
            tuple(decode_placement_link(*link.decode()) for link in packet.placement),
        )
    except ValueError as exc:
        raise PeerContractError("invalid agent message peer packet") from exc


@dataclass(frozen=True, slots=True)
class AgentMessagePeerExchange:
    client: httpx.AsyncClient
    endpoint_for: Callable[[str], httpx.URL]
    resolve_endpoint: Callable[[httpx.URL], Awaitable[httpx.URL]] | None = None

    async def __call__(self, packet: AgentMessagePacket) -> AgentMessagePacket:
        raw = await self.post_peer(
            packet.envelope.audience_node,
            AGENT_MESSAGE_PEER_PATH,
            _encode(packet),
            limit=MAX_AGENT_MESSAGE_PACKET_BYTES,
        )
        return _decode(raw)

    async def post_peer(self, node: str, path: str, payload: bytes, *, limit: int) -> bytes:
        try:
            endpoint = self.endpoint_for(node)
        except KeyError as exc:
            raise ConnectionError("target has no configured peer endpoint") from exc
        if endpoint.scheme not in {"http", "https"} or not endpoint.host or endpoint.userinfo:
            raise PeerContractError("invalid peer endpoint")
        if self.resolve_endpoint is not None:
            endpoint = await self.resolve_endpoint(endpoint)
        url = endpoint.copy_with(path=path, query=None, fragment=None)
        raw = bytearray()
        try:
            async with self.client.stream(
                "POST",
                url,
                content=payload,
                headers={"Content-Type": _JSON, "Accept-Encoding": "identity"},
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise ConnectionError("peer refused or could not satisfy the request")
                async for part in response.aiter_raw(chunk_size=65536):
                    if len(raw) + len(part) > limit:
                        raise PeerContractError("peer reply exceeds the limit")
                    raw.extend(part)
        except httpx.RequestError as exc:
            raise ConnectionError("peer exchange failed") from exc
        return bytes(raw)


def agent_message_peer_route(
    delivery: AgentMessageDelivery,
    *,
    additional_receiver: Callable[[AgentMessagePacket], AgentMessagePacket] | None = None,
    additional_actions: frozenset[str] = frozenset(),
) -> RouteHandler:
    async def handler(raw: bytes) -> tuple[int, bytes, str]:
        try:
            packet = _decode(raw)
            receive = delivery.receive
            if packet.envelope.action in additional_actions and additional_receiver is not None:
                receive = additional_receiver
            reply = await asyncio.to_thread(receive, packet)
            return 200, _encode(reply), _JSON
        except OperationKeyConflictError:
            return 409, b'{"error":"agent message operation key conflict"}', _JSON
        except PrincipalNotAuthorizedError:
            return 403, b'{"error":"agent message principal refused"}', _JSON
        except ValueError:
            return 422, b'{"error":"agent message peer proof refused"}', _JSON
        except (
            AgentFrozenError,
            NotCurrentOwnerError,
            StaleOwnerRouteError,
            UnprovenFutureRouteError,
            ConnectionError,
        ):
            return 503, b'{"error":"agent message owner unavailable"}', _JSON

    return handler
