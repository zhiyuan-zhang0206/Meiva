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
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.host_deploy import (
    PeerDeployService,
    build_deploy_route_table,
)
from services.agent_runner.host_deploy.contracts import resolve_host_config_path

from ..config import NodeConfig, PeerConfig, read_local_token
from .agent_calls import AgentPeerCalls
from .endpoint import peer_endpoint, resolve_peer_endpoint
from .host_deliver import HostDeliverClient, host_deliver_peer_route
from .host_status import HostStatusPeer
from .listener import PeerRoute, StreamPeerRoute, serve_peer_listener
from .machine_peer import MachineSchedulePeer
from .machine_peer_wire import MACHINE_LOOKUP, MACHINE_SUBMIT, MachineScheduleGrant
from .operator_relay import OperatorRelay
from .operator_roster import OperatorWorkersPeer
from .operator_wire import (
    MAX_OPERATOR_REQUEST,
    OPERATOR_DIRECTORY_PATH,
    OPERATOR_PEER_PATH,
    OPERATOR_ROSTER_PATH,
)


def read_cluster_token(peer: PeerConfig, home: Path) -> str:
    """The cluster-wide peer bearer token; a missing or unreadable file stops the host at boot."""
    try:
        return read_local_token(peer.cluster_token_file, home=home)
    except (OSError, ValueError) as error:
        raise ValueError(
            f"cluster token file {peer.cluster_token_file} is unusable ({error}); every peer Node "
            "needs the same private cluster token, provisioned by the host_deploy cutover"
        ) from error


@dataclass(frozen=True, slots=True)
class PeerWorker:
    delivery: AgentMessageDelivery
    exchange: AgentMessagePeerExchange
    config: PeerConfig
    sign: Callable[[bytes], bytes]
    machine: MachineSchedulePeer | None
    bearer_token: str
    status: HostStatusPeer | None = None
    agent_calls: AgentPeerCalls | None = None
    host_deliver: HostDeliverClient | None = None
    http_client: httpx.AsyncClient | None = None
    endpoints: Mapping[str, httpx.URL] | None = None
    mint_nonce: Callable[[], str] | None = None


def digest_local_token(token: str) -> str:
    return sha256(token.encode("ascii")).hexdigest()


async def start_peer_worker(
    serving: AsyncExitStack,
    peer: PeerConfig | None,
    trust: ClusterTrust,
    writes: HostLocalWrites,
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
    bearer_token = read_cluster_token(peer, home)
    exchange = AgentMessagePeerExchange(
        client,
        endpoints.__getitem__,
        partial(resolve_peer_endpoint, peer),
        bearer_token=bearer_token,
        local_node=writes.node.local_node,
    )
    machine = None if not grants else MachineSchedulePeer(writes, signer.sign, grants)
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
    _ = nonce
    status = None
    if clock is not None:
        status = HostStatusPeer(
            writes.node.local_node,
            frozenset(endpoints),
            exchange,
            clock,
        )
    return PeerWorker(
        delivery,
        exchange,
        peer,
        signer.sign,
        machine,
        bearer_token,
        status,
        host_deliver=host_deliver,
        http_client=client,
        endpoints=endpoints,
        mint_nonce=nonce,
    )


def _deploy_peer_routes(
    peer: PeerWorker,
    home: Path,
    route_clock: Callable[[], datetime] | None,
    deploy_context: tuple[NodeConfig, Path | None, Path, int, bool] | None,
) -> tuple[StreamPeerRoute, ...]:
    if deploy_context is None or route_clock is None or peer.mint_nonce is None:
        return ()
    node_cfg, cfg_path, u_home, u_uid, is_darwin = deploy_context
    deploy_svc = PeerDeployService(
        host_home=home,
        config_path=resolve_host_config_path(home) if cfg_path is None else cfg_path,
        user_home=u_home,
        local_node=node_cfg.node,
        port=node_cfg.port,
        uid=u_uid,
        darwin=is_darwin,
        deploy_config=node_cfg.deploy,
        read_trust=peer.delivery.writes.read_membership_snapshot,
        clock=route_clock,
        mint_nonce=peer.mint_nonce,
        endpoints=dict(peer.endpoints or {}),
        resolve_endpoint=partial(resolve_peer_endpoint, peer.config),
        http_client=peer.http_client,
        sign=peer.sign,
        bearer_token=peer.bearer_token,
    )
    return tuple(
        StreamPeerRoute(path, handler, limit)
        for path, handler, limit in build_deploy_route_table(deploy_svc)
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
    deploy_context: tuple[NodeConfig, Path | None, Path, int, bool] | None = None,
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
        None
        if operator is None
        else PeerRoute(OPERATOR_DIRECTORY_PATH, operator.receive_directory, MAX_OPERATOR_REQUEST),
        None
        if operator is None
        else PeerRoute(OPERATOR_ROSTER_PATH, operator.receive_roster, MAX_OPERATOR_REQUEST),
        None if workers is None else workers.route(),
        *(() if peer.status is None else peer.status.routes()),
        *_deploy_peer_routes(peer, home, route_clock, deploy_context),
        *extra_routes,
    )
    cluster_token_digest = digest_local_token(peer.bearer_token)
    await serve_peer_listener(
        peer.config,
        home,
        image,
        stop,
        routes,
        poll_s=poll_s,
        cluster_token_digest=cluster_token_digest,
    )
