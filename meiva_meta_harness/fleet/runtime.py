from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path

import httpx

from base.native_process.loaded_commit import LoadedCommit
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import (
    AgentMessageDelivery,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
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
from meiva_meta_harness.fleet.config import PeerConfig
from meiva_meta_harness.fleet.desktop_mcp import DesktopMcpPeer
from meiva_meta_harness.fleet.endpoint import peer_endpoint, resolve_peer_endpoint
from meiva_meta_harness.fleet.host_status import (
    HostStatusPeer,
)
from meiva_meta_harness.fleet.listener import PeerRoute, StreamPeerRoute, serve_peer_listener
from meiva_meta_harness.fleet.user.directory import PeerDirectory
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.host.host_bootstrap import meiva_token_file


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
    endpoints: Mapping[str, httpx.URL] | None = None
    desktop_mcp: DesktopMcpPeer | None = None


async def start_peer_worker(
    peer: PeerConfig | None,
    writes: HostLocalWrites,
    home: Path,
    *,
    timeout_s: float = 5.0,
    clock: Callable[[], datetime] | None = None,
    user_home_dir: Path | None = None,
) -> PeerWorker | None:
    if peer is None:
        return None
    endpoints = {node: peer_endpoint(url, peer) for node, url in peer.endpoints.items()}
    bearer_token = read_cluster_token(home)
    tls = None
    if any(url.scheme == "https" for url in endpoints.values()):
        tls = await asyncio.to_thread(httpx.create_ssl_context, trust_env=False)
    exchange = AgentMessagePeerExchange(
        endpoints.__getitem__,
        partial(resolve_peer_endpoint, peer),
        bearer_token=bearer_token,
        timeout_s=timeout_s,
        tls=tls,
    )
    local_host = writes.node.local_node
    directory = PeerDirectory(exchange, local_host, writes.node.known_hosts)
    delivery = AgentMessageDelivery(writes, directory, exchange)
    status = None
    if clock is not None:
        status = HostStatusPeer(
            local_host,
            writes.node.known_hosts,
            exchange,
            clock,
        )
    desktop_mcp = DesktopMcpPeer(
        local_host=local_host,
        known_hosts=writes.node.known_hosts,
        peer_hosts=frozenset(endpoints) - {local_host},
        exchange=exchange,
        home=home,
        user_home_dir=user_home_dir,
    )
    return PeerWorker(
        delivery,
        exchange,
        peer,
        bearer_token,
        directory,
        status,
        endpoints=endpoints,
        desktop_mcp=desktop_mcp,
    )


async def serve_peer_worker(
    peer: PeerWorker,
    home: Path,
    image: LoadedCommit,
    stop: asyncio.Event,
    ready: Callable[[], None],
    *,
    user: UserRelay | None,
    extra_routes: tuple[PeerRoute | StreamPeerRoute, ...] = (),
) -> None:
    calls = peer.agent_calls
    handler = agent_message_peer_route(
        peer.delivery,
        agent_call=None if calls is None else calls.peer_handler(),
    )
    routes = (
        PeerRoute(AGENT_MESSAGE_PEER_PATH, handler, MAX_AGENT_MESSAGE_PACKET_BYTES),
        *(() if user is None else user.routes()),
        *(() if peer.status is None else peer.status.routes()),
        *(() if peer.desktop_mcp is None else (peer.desktop_mcp.route(),)),
        *extra_routes,
    )
    cluster_token_digest = digest_local_token(peer.bearer_token)
    await serve_peer_listener(
        peer.config,
        home,
        image,
        stop,
        ready,
        routes,
        cluster_token_digest=cluster_token_digest,
    )
