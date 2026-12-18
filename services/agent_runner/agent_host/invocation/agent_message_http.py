import asyncio
from base64 import b64decode, b64encode
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx
from pydantic import UUID7, BaseModel, ConfigDict

from base.agents.inbox.host_write import (
    AgentFrozenError,
    NotCurrentHostError,
    NotHomeError,
    OperationKeyConflictError,
    PrincipalNotAuthorizedError,
    StaleHostRouteError,
    UnprovenFutureHostError,
)
from base.cluster.authority.generation import UnsupportedGenerationError
from base.cluster.authority.peer_contract.agent_numbers import AgentNumberConflictError
from base.cluster.authority.peer_contract.trust import PeerContractError, canonical_json
from base.daemon.http_transport import RouteHandler
from base.host.net.peer_exchange import PeerReplyTooLargeError, post_peer_bytes

from .agent_message_delivery import AgentMessageDelivery
from .agent_message_wire import AgentMessagePacket

AGENT_MESSAGE_PEER_PATH = "/host-local/agent-message"
MAX_AGENT_MESSAGE_PACKET_BYTES = 1024 * 1024
# `not_home`: the addressed agent's host is another node. The caller refreshes its peer directory
# once and asks again; an older caller treats it like any other refusal.
NOT_HOME_STATUS = 421

_JSON = "application/json"


class _Packet(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    sender: str
    audience: str
    agent: UUID7
    action: str
    body: str


def _encode(packet: AgentMessagePacket) -> bytes:
    raw = (
        _Packet(
            sender=packet.sender,
            audience=packet.audience,
            agent=packet.agent,
            action=packet.action,
            body=b64encode(packet.body).decode("ascii"),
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
            packet.sender,
            packet.audience,
            packet.agent,
            packet.action,
            b64decode(packet.body, validate=True),
        )
    except ValueError as exc:
        raise PeerContractError("invalid agent message peer packet") from exc


def _admit_member(delivery: AgentMessageDelivery, packet: AgentMessagePacket) -> bool:
    """Whether the packet comes from another active member and is addressed to this node."""
    local = delivery.writes.node.local_node
    if packet.audience != local or packet.sender == local:
        return False
    try:
        _ = delivery.writes.read_membership_snapshot().require_active(packet.sender)
    except (NotCurrentHostError, PeerContractError):
        return False
    return True


async def unconfigured_exchange(_packet: AgentMessagePacket) -> AgentMessagePacket:
    raise ConnectionError("No peer connection is configured")


@dataclass(frozen=True, slots=True)
class AgentMessagePeerExchange:
    client: httpx.AsyncClient
    endpoint_for: Callable[[str], httpx.URL]
    resolve_endpoint: Callable[[httpx.URL], Awaitable[httpx.URL]] | None = None
    bearer_token: str | None = None
    local_node: str | None = None

    async def __call__(self, packet: AgentMessagePacket) -> AgentMessagePacket:
        raw = await self.post_peer(
            packet.audience,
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
        try:
            return await post_peer_bytes(
                self.client,
                url,
                payload,
                limit=limit,
                bearer_token=self.bearer_token,
                peer_host=self.local_node,
            )
        except PeerReplyTooLargeError as exc:
            raise PeerContractError("peer reply exceeds the limit") from exc


def agent_message_peer_route(
    delivery: AgentMessageDelivery,
    *,
    agent_call: tuple[
        str | frozenset[str], Callable[[AgentMessagePacket], Awaitable[AgentMessagePacket]]
    ]
    | None = None,
) -> RouteHandler:
    async def handler(raw: bytes) -> tuple[int, bytes, str]:
        try:
            packet = _decode(raw)
            if not await asyncio.to_thread(_admit_member, delivery, packet):
                return 403, b'{"error":"agent message sender is not another active member"}', _JSON
            if agent_call is not None and (
                packet.action == agent_call[0]
                if isinstance(agent_call[0], str)
                else packet.action in agent_call[0]
            ):
                reply = await agent_call[1](packet)
            else:
                reply = await asyncio.to_thread(delivery.receive, packet)
            return 200, _encode(reply), _JSON
        except (AgentNumberConflictError, OperationKeyConflictError):
            return 409, b'{"error":"agent message operation key conflict"}', _JSON
        except PrincipalNotAuthorizedError:
            return 403, b'{"error":"agent message principal refused"}', _JSON
        except UnsupportedGenerationError:
            return 422, b'{"code":"unsupported_generation"}', _JSON
        except ValueError:
            return 422, b'{"error":"agent message peer request refused"}', _JSON
        except NotHomeError as exc:
            body = canonical_json({"code": "not_home", "host_node": exc.host_node})
            return NOT_HOME_STATUS, body, _JSON
        except (
            AgentFrozenError,
            NotCurrentHostError,
            StaleHostRouteError,
            UnprovenFutureHostError,
            ConnectionError,
        ):
            return 503, b'{"error":"agent message host unavailable"}', _JSON

    return handler
