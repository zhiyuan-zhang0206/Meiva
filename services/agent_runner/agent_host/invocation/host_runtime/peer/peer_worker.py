from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from hashlib import sha256
from pathlib import Path

import httpx

from base.agents.incarnation.host_sdk import RESTART_REQUEST_LIMIT
from base.host.system.process_supervisor import ProcessSupervisor
from base.native_process.loaded_commit import LoadedCommit
from services.agent_runner.agent_host.invocation.agent_message_delivery import (
    AgentMessageDelivery,
    OutboxSource,
)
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

from ..config import HostConfig, PeerConfig, read_local_token
from .agent_calls import AgentPeerCalls
from .directory import PeerDirectory
from .endpoint import peer_endpoint, resolve_peer_endpoint
from .host_deliver import HostDeliverClient, host_deliver_peer_route
from .host_status import HostStatusPeer
from .listener import PeerRoute, StreamPeerRoute, serve_peer_listener
from .user_relay import UserRelay
from .user_roster import UserWorkersPeer
from .user_wire import (
    MAX_USER_REQUEST,
    USER_AGENTS_PATH,
    USER_DIRECTORY_PATH,
    USER_LINEAGE_PATH,
    USER_NOTIFICATIONS_PATH,
    USER_PEER_PATH,
    USER_ROSTER_PATH,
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
    bearer_token: str
    directory: PeerDirectory
    status: HostStatusPeer | None = None
    agent_calls: AgentPeerCalls | None = None
    host_deliver: HostDeliverClient | None = None
    http_client: httpx.AsyncClient | None = None
    endpoints: Mapping[str, httpx.URL] | None = None


def digest_local_token(token: str) -> str:
    return sha256(token.encode("ascii")).hexdigest()


async def start_peer_worker(
    serving: AsyncExitStack,
    peer: PeerConfig | None,
    writes: HostLocalWrites,
    home: Path,
    *,
    wake_outbox: Callable[[OutboxSource], None],
    timeout_s: float = 5.0,
    clock: Callable[[], datetime] | None = None,
) -> PeerWorker | None:
    if peer is None:
        return None
    endpoints = {node: peer_endpoint(url, peer) for node, url in peer.endpoints.items()}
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
    directory = PeerDirectory(exchange, writes.node.local_node, frozenset(endpoints))
    delivery = AgentMessageDelivery(writes, wake_outbox, directory)
    host_deliver = HostDeliverClient(
        client=client,
        endpoints=endpoints,
        resolve_endpoint=partial(resolve_peer_endpoint, peer),
        local_node=writes.node.local_node,
        bearer_token=bearer_token,
    )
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
        bearer_token,
        directory,
        status,
        host_deliver=host_deliver,
        http_client=client,
        endpoints=endpoints,
    )


def _deploy_peer_routes(
    peer: PeerWorker,
    home: Path,
    route_clock: Callable[[], datetime] | None,
    deploy_context: tuple[HostConfig, Path | None, Path, int] | None,
    supervisor: ProcessSupervisor | None,
) -> tuple[StreamPeerRoute, ...]:
    if deploy_context is None or route_clock is None:
        return ()
    if supervisor is None:
        raise ValueError("deploy peer routes require a ProcessSupervisor")
    node_cfg, cfg_path, u_home, u_uid = deploy_context
    deploy_svc = PeerDeployService(
        host_home=home,
        config_path=resolve_host_config_path(home) if cfg_path is None else cfg_path,
        user_home=u_home,
        local_node=node_cfg.node,
        port=node_cfg.port,
        uid=u_uid,
        deploy_config=node_cfg.deploy,
        supervisor=supervisor,
        clock=route_clock,
        endpoints=dict(peer.endpoints or {}),
        resolve_endpoint=partial(resolve_peer_endpoint, peer.config),
        http_client=peer.http_client,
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
    user: UserRelay | None,
    workers: UserWorkersPeer | None = None,
    clock: Callable[[], datetime] | None = None,
    extra_routes: tuple[PeerRoute, ...] = (),
    deploy_context: tuple[HostConfig, Path | None, Path, int] | None = None,
    supervisor: ProcessSupervisor | None = None,
) -> None:
    calls = peer.agent_calls
    handler = agent_message_peer_route(
        peer.delivery,
        agent_call=None if calls is None else calls.peer_handler(),
    )
    route_clock = clock
    routes = (
        PeerRoute(AGENT_MESSAGE_PEER_PATH, handler, MAX_AGENT_MESSAGE_PACKET_BYTES),
        host_deliver_peer_route(
            peer.delivery.writes, local_node=peer.delivery.writes.node.local_node
        ),
        None if user is None else PeerRoute(USER_PEER_PATH, user.receive, RESTART_REQUEST_LIMIT),
        None
        if user is None
        else PeerRoute(USER_DIRECTORY_PATH, user.receive_directory, MAX_USER_REQUEST),
        None
        if user is None
        else PeerRoute(USER_ROSTER_PATH, user.receive_roster, MAX_USER_REQUEST),
        None
        if user is None
        else PeerRoute(USER_LINEAGE_PATH, user.receive_lineage, MAX_USER_REQUEST),
        None
        if user is None
        else PeerRoute(USER_AGENTS_PATH, user.receive_agents, MAX_USER_REQUEST),
        None
        if user is None
        else PeerRoute(USER_NOTIFICATIONS_PATH, user.receive_notifications, MAX_USER_REQUEST),
        None if workers is None else workers.route(),
        *(() if peer.status is None else peer.status.routes()),
        *_deploy_peer_routes(peer, home, route_clock, deploy_context, supervisor),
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
