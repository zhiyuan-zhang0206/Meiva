import asyncio
import logging
import ssl
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

import httpx

from base.daemon.http_transport import RouteHandler
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from meiva_meta_harness.agent_host.invocation.agent_message_wire import (
    MAX_AGENT_MESSAGE_PACKET_BYTES,
    AgentMessagePacket,
    decode_agent_message,
    encode_agent_message,
)
from meiva_meta_harness.domain.birth.spawn_refusal import SpawnRefusedError
from meiva_meta_harness.domain.inbox.host_write import (
    NotCurrentHostError,
    OperationKeyConflictError,
    PrincipalNotAuthorizedError,
)
from meiva_meta_harness.domain.peer_contract.trust import PeerContractError
from meiva_meta_harness.fleet.agents.agent_call_wire import SPAWN_ACTIONS
from meiva_meta_harness.host.net.peer_exchange import (
    CATALOGUE_CHECK_TIMEOUT_S,
    PeerErrorReply,
    PeerReplyTooLargeError,
    PeerUnreachableError,
    classified_send,
    open_peer_stream,
    peer_client,
    post_peer_bytes,
)

AGENT_MESSAGE_PEER_PATH = "/host-local/agent-message"

_JSON = "application/json"
_log = logging.getLogger(__name__)


def _error(status: int, message: str) -> tuple[int, bytes, str]:
    return status, PeerErrorReply(error=message).model_dump_json().encode(), _JSON


def _admit_member(delivery: AgentMessageDelivery, packet: AgentMessagePacket) -> bool:
    """Whether the packet comes from another known cluster host and is addressed to this node."""
    local = delivery.writes.node.local_node
    return (
        packet.audience == local
        and packet.sender != local
        and delivery.writes.is_known_host(packet.sender)
    )


@dataclass(frozen=True, slots=True)
class AgentMessagePeerExchange:
    endpoint_for: Callable[[str], httpx.URL]
    resolve_endpoint: Callable[[httpx.URL], Awaitable[httpx.URL]] | None = None
    bearer_token: str | None = None
    timeout_s: float = 5.0
    # Loaded once for the https peers; a plaintext fleet has none.
    tls: ssl.SSLContext | None = None
    # What a test answers requests with; None is the network.
    transport: httpx.AsyncBaseTransport | None = None

    async def __call__(self, packet: AgentMessagePacket) -> AgentMessagePacket:
        """Send one packet to the Host it names; fails as `classified_send` says."""
        with classified_send():
            raw = await self.post_peer(
                packet.audience,
                AGENT_MESSAGE_PEER_PATH,
                encode_agent_message(packet),
                limit=MAX_AGENT_MESSAGE_PACKET_BYTES,
                timeout_s=(CATALOGUE_CHECK_TIMEOUT_S if packet.action in SPAWN_ACTIONS else None),
            )
        return decode_agent_message(raw)

    async def _url(self, node: str, path: str) -> httpx.URL:
        try:
            endpoint = self.endpoint_for(node)
        except KeyError as exc:
            raise PeerUnreachableError("target has no configured peer endpoint") from exc
        if endpoint.scheme not in {"http", "https"} or not endpoint.host or endpoint.userinfo:
            raise PeerContractError("invalid peer endpoint")
        if self.resolve_endpoint is not None:
            try:
                endpoint = await self.resolve_endpoint(endpoint)
            except OSError as exc:
                raise PeerUnreachableError(str(exc)) from exc
        return endpoint.copy_with(path=path, query=None, fragment=None)

    async def stream_peer(
        self, node: str, path: str, payload: bytes, *, statuses: frozenset[int] = frozenset({200})
    ) -> AbstractAsyncContextManager[httpx.Response]:
        url = await self._url(node, path)
        return open_peer_stream(
            peer_client(url, self.timeout_s, self.tls, self.transport),
            url,
            payload,
            self.bearer_token,
            statuses=statuses,
        )

    async def post_peer(
        self,
        node: str,
        path: str,
        payload: bytes,
        *,
        limit: int,
        timeout_s: float | None = None,
    ) -> bytes:
        url = await self._url(node, path)
        try:
            return await post_peer_bytes(
                peer_client(url, self.timeout_s, self.tls, self.transport),
                url,
                payload,
                limit=limit,
                bearer_token=self.bearer_token,
                timeout_s=timeout_s,
            )
        except PeerReplyTooLargeError as exc:
            raise PeerContractError("peer reply exceeds the limit") from exc


async def stream_body(response: httpx.Response) -> AsyncGenerator[bytes]:
    """The body of a `stream_peer` response for a reader outside its context manager, which hears
    of a lost peer as `ConnectionError`."""
    try:
        async for part in response.aiter_bytes():
            yield part
    except httpx.HTTPError as error:
        raise ConnectionError(f"peer stream ended: {type(error).__name__}") from error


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
            packet = decode_agent_message(raw)
            if not await asyncio.to_thread(_admit_member, delivery, packet):
                return _error(403, "agent message sender is not another known cluster host")
            if agent_call is not None and (
                packet.action == agent_call[0]
                if isinstance(agent_call[0], str)
                else packet.action in agent_call[0]
            ):
                reply = await agent_call[1](packet)
            else:
                reply = await asyncio.to_thread(delivery.receive, packet)
            return 200, encode_agent_message(reply), _JSON
        except OperationKeyConflictError:
            return _error(409, "agent message operation key conflict")
        except PrincipalNotAuthorizedError:
            return _error(403, "agent message principal refused")
        except SpawnRefusedError as exc:
            _log.warning("Spawn for another machine refused: %s", exc)
            return _error(422, str(exc))
        except ValueError:
            return _error(422, "agent message peer request refused")
        except NotCurrentHostError as exc:
            return _error(503, str(exc))
        except ConnectionError:
            return _error(503, "agent message host unavailable")

    return handler
