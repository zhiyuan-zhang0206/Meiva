from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path

import httpx

from base.native_process.loaded_commit import LoadedCommit
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import (
    AgentMessageDelivery,
    OutboxSource,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    HostConfig,
    digest_local_token,
    read_local_token,
)
from meiva_meta_harness.fleet.agents.agent_calls import AgentPeerCalls
from meiva_meta_harness.fleet.agents.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    MAX_AGENT_MESSAGE_PACKET_BYTES,
    AgentMessagePeerExchange,
    agent_message_peer_route,
)
from meiva_meta_harness.fleet.agents.host_deliver import HostDeliverClient, host_deliver_peer_route
from meiva_meta_harness.fleet.config import PeerConfig
from meiva_meta_harness.fleet.endpoint import peer_endpoint, resolve_peer_endpoint
from meiva_meta_harness.fleet.host_status import (
    HostStatusPeer,
    deterministic_probe_jitter_s,
    probe_rank,
)
from meiva_meta_harness.fleet.listener import PeerRoute, StreamPeerRoute, serve_peer_listener
from meiva_meta_harness.fleet.ops.peer_routes import PeerDeployService, build_deploy_route_table
from meiva_meta_harness.fleet.user.directory import PeerDirectory
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.host.host_bootstrap import meiva_token_file
from meiva_meta_harness.host.system.process_supervisor import ProcessSupervisor
from meiva_meta_harness.host_deploy.contracts import resolve_host_config_path


def read_cluster_token(home: Path) -> str:
    """The unified Fleet bearer token (`meiva.token`); a missing or unreadable file stops boot."""
    token_path = meiva_token_file(home)
    try:
        return read_local_token(token_path, home=home)
    except (OSError, ValueError) as error:
        raise ValueError(
            f"meiva.token at {token_path} is unusable ({error}); every Fleet Host "
            "uses the same private meiva.token for browser, CLI, and peer authentication"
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
    bearer_token = read_cluster_token(home)
    exchange = AgentMessagePeerExchange(
        client,
        endpoints.__getitem__,
        partial(resolve_peer_endpoint, peer),
        bearer_token=bearer_token,
    )
    directory = PeerDirectory(exchange, writes.node.local_node, writes.node.known_hosts)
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
        rank = probe_rank(
            writes.node.local_node,
            writes.node.known_hosts,
            peer.preferred_probe_hosts,
        )
        jitter_s = 0.0 if rank == 0 else deterministic_probe_jitter_s(writes.node.local_node)
        status = HostStatusPeer(
            writes.node.local_node,
            writes.node.known_hosts,
            exchange,
            clock,
            preferred_probe_hosts=peer.preferred_probe_hosts,
            cold_start_jitter_s=jitter_s,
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
    host_config, cfg_path, u_home, u_uid = deploy_context
    deploy_svc = PeerDeployService(
        host_home=home,
        config_path=resolve_host_config_path(home) if cfg_path is None else cfg_path,
        user_home=u_home,
        local_node=host_config.node,
        port=host_config.port,
        uid=u_uid,
        deploy_config=host_config.deploy,
        supervisor=supervisor,
        memory_search_uri=host_config.memory_search_uri,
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
    clock: Callable[[], datetime] | None = None,
    extra_routes: tuple[PeerRoute | StreamPeerRoute, ...] = (),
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
        *(() if user is None else user.routes()),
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
