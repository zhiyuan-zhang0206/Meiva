from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from sqlite3 import Error as SQLiteError

from base.agents.inbox.owner_write import NotCurrentOwnerError
from base.api_contracts.status import LiveOwnerPeerObservation, LiveOwnerState, LiveOwnerStatus
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    check_signature,
)
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange

from .owner_status_wire import OwnerStatusChallenge, SignedOwnerStatus, reply_message

OWNER_STATUS_PATH = "/owner-local/status"
OWNER_STATUS_PEER_PATH = "/owner-local/status-peer"
OWNER_STATUS_PACKET_LIMIT = 2_048
_QUERY_TIMEOUT_S = 1.5
_FRESHNESS = timedelta(seconds=10)

type _Answer = tuple[int, bytes, str]


@dataclass(frozen=True, slots=True)
class LiveOwnerStatusPeer:
    node: str
    endpoints: frozenset[str]
    read_trust: Callable[[], ClusterTrust]
    exchange: AgentMessagePeerExchange
    sign: Callable[[bytes], bytes]
    nonce: Callable[[], str]
    clock: Callable[[], datetime]

    async def observe(self, node: str, trust: ClusterTrust) -> LiveOwnerPeerObservation:
        state: LiveOwnerState = "unverified"
        if node in self.endpoints:
            try:
                async with asyncio.timeout(_QUERY_TIMEOUT_S):
                    await self._probe(node, trust)
                state = "responding"
            except (OSError, ValueError, SQLiteError, NotCurrentOwnerError):
                state = "unavailable"
        return LiveOwnerPeerObservation(node=node, state=state)

    async def _probe(self, node: str, trust: ClusterTrust) -> None:
        challenge = OwnerStatusChallenge(
            cluster=trust.cluster_id,
            membership=trust.revision.digest,
            sender=self.node,
            audience=node,
            nonce=self.nonce(),
            issued_at=self.clock(),
        )
        raw = challenge.wire()
        signed = SignedOwnerStatus(payload=raw.decode(), signature=self.sign(raw).hex())
        reply = await self.exchange.post_peer(
            node, OWNER_STATUS_PEER_PATH, signed.model_dump_json().encode(), limit=64
        )
        check_signature(trust.verify, trust.require_active(node), reply_message(raw), reply)

    async def receive(self, raw: bytes) -> _Answer:
        try:
            answer = await asyncio.to_thread(self._respond, raw)
        except (ValueError, NotCurrentOwnerError, SQLiteError):
            return 403, b'{"error":"owner status proof refused"}', "application/json"
        return 200, answer, "application/octet-stream"

    def _respond(self, raw: bytes) -> bytes:
        signed = SignedOwnerStatus.model_validate_json(raw)
        payload = signed.payload.encode()
        challenge = OwnerStatusChallenge.model_validate_json(payload)
        trust = self.read_trust()
        if (
            payload != challenge.wire()
            or (challenge.cluster, challenge.membership, challenge.audience)
            != (trust.cluster_id, trust.revision.digest, self.node)
            or challenge.sender == self.node
            or abs(self.clock() - challenge.issued_at) > _FRESHNESS
        ):
            raise PeerContractError("owner status challenge is outside its current peer scope")
        check_signature(
            trust.verify,
            trust.require_active(challenge.sender),
            payload,
            bytes.fromhex(signed.signature),
        )
        return self.sign(reply_message(payload))


@dataclass(frozen=True, slots=True)
class LocalOwnerStatus:
    node: str
    read_trust: Callable[[], ClusterTrust]
    clock: Callable[[], datetime]
    peer: LiveOwnerStatusPeer | None

    async def read(self, raw: bytes) -> _Answer:
        if raw != b"{}":
            return 400, b'{"error":"owner status takes no parameters"}', "application/json"
        try:
            trust = await asyncio.to_thread(self.read_trust)
            peers = await self._collect(trust)
            if (await asyncio.to_thread(self.read_trust)).revision != trust.revision:
                raise PeerContractError("owner membership changed during observation")
        except (ValueError, NotCurrentOwnerError, SQLiteError):
            return 503, b'{"error":"owner status is unavailable"}', "application/json"
        result = LiveOwnerStatus(node=self.node, observed_at=self.clock(), peers=peers)
        return 200, result.model_dump_json().encode(), "application/json"

    async def _collect(self, trust: ClusterTrust) -> tuple[LiveOwnerPeerObservation, ...]:
        names = sorted(
            key.node_id
            for key in trust.revision.keys
            if key.node_id != self.node and key.node_id not in trust.revoked
        )
        peer = self.peer
        if peer is None:
            return tuple(LiveOwnerPeerObservation(node=node, state="unverified") for node in names)
        return tuple(await asyncio.gather(*(peer.observe(node, trust) for node in names)))
