from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from base.cluster.authority.peer_contract.trust import ClusterTrust
from base.native_process.loaded_commit import LoadedCommit
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    MAX_AGENT_MESSAGE_PACKET_BYTES,
    AgentMessagePeerExchange,
    agent_message_peer_route,
)
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites

from ..config import PeerConfig, read_local_token
from .agent_calls import AgentPeerCalls
from .endpoint import peer_endpoint, resolve_peer_endpoint
from .host_deliver import HostDeliverClient, host_deliver_peer_route
from .listener import PeerRoute, serve_peer_listener
from .machine_peer import MachineSchedulePeer
from .machine_peer_wire import MACHINE_LOOKUP, MACHINE_SUBMIT, MachineScheduleGrant
from .operator_relay import OperatorRelay
from .operator_roster import OperatorWorkersPeer
from .operator_wire import MAX_OPERATOR_REQUEST, OPERATOR_PEER_PATH
from .owner_status import LiveOwnerStatusPeer


@dataclass(frozen=True, slots=True)
class PeerWorker:
    delivery: AgentMessageDelivery
    exchange: AgentMessagePeerExchange
    config: PeerConfig
    sign: Callable[[bytes], bytes]
    machine: MachineSchedulePeer | None
    status: LiveOwnerStatusPeer | None = None
    agent_calls: AgentPeerCalls | None = None
    host_deliver: HostDeliverClient | None = None
    http_client: httpx.AsyncClient | None = None
    endpoints: Mapping[str, httpx.URL] | None = None
    bearer_token: str | None = None


def digest_local_token(token: str) -> str:
    return sha256(token.encode("ascii")).hexdigest()


async def start_peer_worker(
    serving: AsyncExitStack,
    peer: PeerConfig | None,
    trust: ClusterTrust,
    writes: OwnerLocalWrites,
    home: Path,
    *,
    grants: Mapping[str, MachineScheduleGrant],
    owner_uid: int,
    wake_outbox: Callable[[UUID], None],
    timeout_s: float = 5.0,
    nonce: Callable[[], str] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> PeerWorker | None:
    if peer is None:
        return None
    signer = Ed25519PrivateKey.from_private_bytes(
        peer.read_enrolled_key(home=home, owner_uid=owner_uid)
    )
    if signer.public_key().public_bytes_raw() != trust.require_active(writes.node.local_node):
        raise ValueError("node private key does not match the node's enrolled public key")
    endpoints = {node: peer_endpoint(url, peer) for node, url in peer.endpoints.items()}
    for node in endpoints:
        _ = trust.require_active(node)
    delivery = AgentMessageDelivery(writes, signer.sign, wake_outbox)
    client = await serving.enter_async_context(
        httpx.AsyncClient(timeout=timeout_s, trust_env=False)
    )
    exchange = AgentMessagePeerExchange(
        client, endpoints.__getitem__, partial(resolve_peer_endpoint, peer)
    )
    machine = None if not grants else MachineSchedulePeer(writes, signer.sign, grants)
    bearer_token = (
        None
        if peer.cluster_token_file is None
        else read_local_token(peer.cluster_token_file, home=home)
    )
    host_deliver = (
        None
        if clock is None
        else HostDeliverClient(
            client=client,
            endpoints=endpoints,
            resolve_endpoint=partial(resolve_peer_endpoint, peer),
            sign=signer.sign,
            clock=clock,
            cluster_id=trust.cluster_id,
            local_node=writes.node.local_node,
            bearer_token=bearer_token,
        )
    )
    status = None
    if nonce is not None and clock is not None:
        status = LiveOwnerStatusPeer(
            writes.node.local_node,
            frozenset(endpoints),
            writes.read_membership_snapshot,
            exchange,
            signer.sign,
            nonce,
            clock,
        )
    return PeerWorker(
        delivery,
        exchange,
        peer,
        signer.sign,
        machine,
        status,
        host_deliver=host_deliver,
        http_client=client,
        endpoints=endpoints,
        bearer_token=bearer_token,
    )


async def serve_peer_worker(
    peer: PeerWorker,
    home: Path,
    image: LoadedCommit,
    stop: asyncio.Event,
    *,
    poll_s: float,
    operator: OperatorRelay | None,
    workers: OperatorWorkersPeer | None = None,
    clock: Callable[[], datetime] | None = None,
    extra_routes: tuple[PeerRoute, ...] = (),
) -> None:
    calls = peer.agent_calls
    handler = agent_message_peer_route(
        peer.delivery,
        additional_receiver=None if peer.machine is None else peer.machine.receive,
        additional_actions=frozenset({MACHINE_SUBMIT, MACHINE_LOOKUP}),
        agent_call=None if calls is None else calls.peer_handler(),
    )
    route_clock = (
        clock
        if clock is not None
        else (None if peer.host_deliver is None else peer.host_deliver.clock)
    )
    cluster_id = (
        peer.host_deliver.cluster_id
        if peer.host_deliver is not None
        else peer.delivery.writes.node.membership.cluster_id
    )
    routes = (
        PeerRoute(AGENT_MESSAGE_PEER_PATH, handler, MAX_AGENT_MESSAGE_PACKET_BYTES),
        None
        if route_clock is None
        else host_deliver_peer_route(
            peer.delivery.writes,
            route_clock,
            cluster_id=cluster_id,
            local_node=peer.delivery.writes.node.local_node,
        ),
        None
        if operator is None
        else PeerRoute(OPERATOR_PEER_PATH, operator.receive, MAX_OPERATOR_REQUEST),
        None if workers is None else workers.route(),
        *(() if peer.status is None else peer.status.routes()),
        *extra_routes,
    )
    cluster_token_digest = (
        None
        if peer.config.cluster_token_file is None
        else digest_local_token(read_local_token(peer.config.cluster_token_file, home=home))
    )
    await serve_peer_listener(
        peer.config,
        home,
        image,
        stop,
        routes,
        poll_s=poll_s,
        cluster_token_digest=cluster_token_digest,
    )
