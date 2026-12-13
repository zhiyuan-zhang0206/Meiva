# meiva:link base/cluster/docs/peer-contract.md

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from pydantic import ValidationError

from base.cluster.authority.peer_contract.cluster_read import (
    ClusterReadError,
    ClusterReadQuery,
    HeldPlacement,
    NodeReadRequest,
    OwnerReadPage,
    SignedClusterRead,
    VerifiedOwnerReadPage,
    create_cluster_read_request,
    public_row_id,
    sign_cluster_read_reply,
    verify_cluster_read_reply,
    verify_cluster_read_request,
    verify_owner_read_page,
)
from base.cluster.authority.peer_contract.trust import ClusterTrust, PeerContractError
from base.daemon.http_transport import RouteHandler
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange

from .read_floor import SQLiteReadFloor

CLUSTER_READ_PEER_PATH = "/owner-local/cluster-read"
MAX_CLUSTER_READ_REQUEST_BYTES = 16 * 1024
MAX_CLUSTER_READ_PACKET_BYTES = 16 * 1024 * 1024

_JSON = "application/json"

type ReadProjection = Callable[[ClusterReadQuery], Awaitable[OwnerReadPage]]
type ReadAuthorization = Callable[
    [ClusterReadQuery, tuple[VerifiedOwnerReadPage, ...]], Awaitable[None]
]
type ReadExchange = Callable[[str, bytes], Awaitable[bytes]]


def cluster_read_exchange(peer: AgentMessagePeerExchange) -> ReadExchange:
    async def exchange(node: str, payload: bytes) -> bytes:
        return await peer.post_peer(
            node, CLUSTER_READ_PEER_PATH, payload, limit=MAX_CLUSTER_READ_PACKET_BYTES
        )

    return exchange


def cluster_read_peer_route(
    *,
    node: str,
    allowed: frozenset[str],
    read_trust: Callable[[], ClusterTrust],
    project: ReadProjection,
    sign: Callable[[bytes], bytes],
    held_placement: HeldPlacement | None = None,
) -> RouteHandler:
    def authenticate(raw: bytes) -> NodeReadRequest:
        return verify_cluster_read_request(
            read_trust(), SignedClusterRead.model_validate_json(raw), node=node, allowed=allowed
        )

    def respond(request: NodeReadRequest, page: OwnerReadPage) -> bytes:
        return sign_cluster_read_reply(
            read_trust(), request, page, sign, held_placement=held_placement
        ).wire()

    async def handler(raw: bytes) -> tuple[int, bytes, str]:
        if len(raw) > MAX_CLUSTER_READ_REQUEST_BYTES:
            return 413, b'{"error":"cluster read request exceeds its limit"}', _JSON
        try:
            request = await asyncio.to_thread(authenticate, raw)
        except (PeerContractError, ValidationError):
            return 403, b'{"error":"cluster read peer proof refused"}', _JSON
        try:
            page = await project(request.query)
            reply = await asyncio.to_thread(respond, request, page)
            if len(reply) > MAX_CLUSTER_READ_PACKET_BYTES:
                raise ClusterReadError("cluster read reply exceeds its limit")
        except (PeerContractError, ValidationError, ConnectionError):
            return 503, b'{"error":"cluster read projection unavailable"}', _JSON
        return 200, reply, _JSON

    return handler


def _verify_coverage(
    query: ClusterReadQuery,
    first: tuple[VerifiedOwnerReadPage, ...],
    pages: tuple[VerifiedOwnerReadPage, ...],
) -> None:
    if first is not pages and any(a.page != b.page for a, b in zip(first, pages, strict=True)):
        raise ClusterReadError("cluster read changed between coverage observations")
    scopes: set[UUID] = set()
    identifiers: set[int] = set()
    for verified in pages:
        for scope in verified.page.scopes:
            if scope.agent is not None:
                if scope.agent in scopes:
                    raise ClusterReadError("two nodes claim the same Agent coverage")
                scopes.add(scope.agent)
        for row in verified.page.rows:
            ident = public_row_id(verified.node, query, row)
            if ident in identifiers:
                raise ClusterReadError("two nodes claim the same public identifier")
            identifiers.add(ident)


@dataclass(frozen=True, slots=True, kw_only=True)
class ClusterReadCollector:
    node: str
    expected_nodes: frozenset[str]
    read_trust: Callable[[], ClusterTrust]
    sign: Callable[[bytes], bytes]
    nonce: Callable[[], str]
    exchange: ReadExchange
    read_local: ReadProjection
    authorize_pages: ReadAuthorization
    floor: SQLiteReadFloor
    held_placement: HeldPlacement | None = None

    async def _read(
        self, trust: ClusterTrust, query: ClusterReadQuery, node: str
    ) -> VerifiedOwnerReadPage:
        if node == self.node:
            page = await self.read_local(query)
            return await asyncio.to_thread(
                verify_owner_read_page, trust, node, query, page, held_placement=self.held_placement
            )
        request = create_cluster_read_request(trust, self.node, node, query, self.nonce())
        raw = await self.exchange(node, SignedClusterRead.sign(request, self.sign).wire())
        if len(raw) > MAX_CLUSTER_READ_PACKET_BYTES:
            raise ClusterReadError("cluster read reply exceeds its limit")
        return await asyncio.to_thread(self._verify_reply, trust, request, raw)

    def _verify_reply(
        self, trust: ClusterTrust, request: NodeReadRequest, raw: bytes
    ) -> VerifiedOwnerReadPage:
        return verify_cluster_read_reply(
            trust,
            request,
            SignedClusterRead.model_validate_json(raw),
            held_placement=self.held_placement,
        )

    async def _fanout(
        self, trust: ClusterTrust, query: ClusterReadQuery
    ) -> tuple[VerifiedOwnerReadPage, ...]:
        return tuple(
            await asyncio.gather(
                *(self._read(trust, query, node) for node in sorted(self.expected_nodes))
            )
        )

    async def collect(self, query: ClusterReadQuery) -> tuple[VerifiedOwnerReadPage, ...]:
        try:
            return await self._collect(query)
        except ClusterReadError:
            raise
        except (PeerContractError, ValidationError, ConnectionError) as exc:
            raise ClusterReadError("complete cluster projection is unavailable") from exc

    async def _collect(self, query: ClusterReadQuery) -> tuple[VerifiedOwnerReadPage, ...]:
        trust = await asyncio.to_thread(self.read_trust)
        active = frozenset(key.node_id for key in trust.revision.keys) - trust.revoked
        if self.node not in active or self.expected_nodes != active:
            raise ClusterReadError("cluster read requires every active signed node")
        first = await self._fanout(trust, query)
        confirmed = first if query.search is not None else await self._fanout(trust, query)
        await asyncio.to_thread(_verify_coverage, query, first, confirmed)
        await self.authorize_pages(query, confirmed)
        if (await asyncio.to_thread(self.read_trust)).revision != trust.revision:
            raise ClusterReadError("cluster read membership advanced during collection")
        await asyncio.to_thread(self.floor.accept, trust.revision, query, confirmed)
        if (await asyncio.to_thread(self.read_trust)).revision != trust.revision:
            raise ClusterReadError("cluster read membership advanced before publication")
        return confirmed
