import asyncio
import logging
from collections.abc import Mapping
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from base.agents.inbox.owner_write import AgentFrozenError, NotCurrentOwnerError, OriginPrincipal
from base.api_contracts.agent_contract import Harness
from base.clock import Clock
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.trust import ClusterTrust
from base.daemon.health import start_health_server, stop_health_server
from base.native_process.loaded_commit import LoadedCommit
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    MAX_AGENT_MESSAGE_PACKET_BYTES,
    AgentMessagePeerExchange,
    agent_message_peer_route,
)
from services.agent_runner.agent_host.invocation.owner_boot import OwnerLocalBoot
from services.agent_runner.agent_host.invocation.owner_harness import OwnerHarnessAdapter
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.agent_host.invocation.provider.owner_turn import OwnerHarnessConfig
from services.agent_runner.agent_host.lifecycle.instance import HeldInstanceLock

from .config import NodeConfig, PeerConfig, read_node_key, require_directory, require_executable
from .provision import provision
from .routes import LocalRoutes

_log = logging.getLogger(__name__)
_SQLITE_TIMEOUT_S = 5.0
_PROTECTED_STATE = frozenset({"run", "state"})


@dataclass(frozen=True, slots=True)
class OwnerProcess:
    config: NodeConfig
    image: LoadedCommit
    local_token_digest: str
    environ: Mapping[str, str]
    darwin: bool
    clock: Clock


@dataclass(frozen=True, slots=True)
class _WakeAgents:
    loop: asyncio.AbstractEventLoop
    pending: Mapping[UUID, asyncio.Event]

    def wake(self, agent: UUID) -> None:
        signal = self.pending.get(agent)
        if signal is not None:
            _ = self.loop.call_soon_threadsafe(signal.set)


def _harness_configs(
    process: OwnerProcess, home: Path, active: frozenset[UUID]
) -> dict[UUID, OwnerHarnessConfig]:
    config = process.config
    if not active:
        return {}
    executable = require_executable(config.claude)
    default_provider = require_directory(config.claude_config_dir)
    return {
        entry.agent: OwnerHarnessConfig(
            harness=Harness.CLAUDE_CODE,
            workspace=_external_data(entry.workspace, home=home),
            environ=process.environ,
            executable=executable,
            provider_home=_external_data(entry.claude_config_dir or default_provider, home=home),
            model=entry.model,
            initial_session_id=entry.initial_session_id,
        )
        for entry in config.agents
        if entry.agent in active
    }


def _external_data(path: Path, *, home: Path) -> Path:
    directory = require_directory(path)
    if any(
        directory.is_relative_to(home / name) or (home / name).is_relative_to(directory)
        for name in _PROTECTED_STATE
    ):
        raise ValueError("workspace and provider files must be separate from authority state")
    return directory


async def serve_owner(
    instance: HeldInstanceLock, process: OwnerProcess, stop: asyncio.Event
) -> None:
    home, config = instance.home, process.config
    local_candidates = {agent.agent for agent in config.agents if agent.activate}
    active: set[UUID] = set()
    wake = _WakeAgents(
        asyncio.get_running_loop(), {agent: asyncio.Event() for agent in local_candidates}
    )
    operator = OriginPrincipal(f"operator:{config.cluster}")
    known = frozenset(f"agent:{entry.agent}" for entry in (*config.agents, *config.routes))

    def admit(principal: OriginPrincipal, agent: UUID) -> bool:
        return agent in active and (principal == operator or principal.value in known)

    boot = OwnerLocalBoot(
        MembershipLog(config.cluster, bytes.fromhex(config.operator_key), config.genesis_digest),
        _SQLITE_TIMEOUT_S,
        admit,
        wake,
        lambda _: {},
    )
    writes = boot.open_writer(instance, local_node=config.node, darwin=process.darwin)
    provisioned = await asyncio.to_thread(provision, writes, config)
    active.update(provisioned.local_agents)
    harness_configs = _harness_configs(process, home, provisioned.local_agents)
    harness = OwnerHarnessAdapter(
        harness_configs, timeout_seconds=config.turn_timeout_s, clock=process.clock
    )
    turns = OwnerTurnExecutor(
        writes, harness.run_turn, process.clock.now, resolve_reply=harness.read_reply
    )
    for agent in active:
        _ = await asyncio.to_thread(turns.recover, agent)

    async with AsyncExitStack() as serving:
        peer = await _start_peer(
            serving, config.peer, provisioned.trust, writes, home, process.image
        )
        delivery = None if peer is None else peer.delivery
        local_routes = LocalRoutes(writes, turns, active, operator)
        server = await start_health_server(
            "agent_host",
            config.port,
            home=home,
            image=process.image,
            auth_digests=frozenset({process.local_token_digest}),
            extra_routes=local_routes.build(delivery),
        )
        _ = serving.push_async_callback(stop_health_server, server)
        _log.info("Owner-local agent host ready on 127.0.0.1:%s", config.port)

        async with asyncio.TaskGroup() as tasks:
            for agent in active:
                _ = tasks.create_task(
                    _run_inbox(turns, agent, wake.pending[agent], stop, poll_s=config.poll_s)
                )
            if peer is not None:
                for agent in active:
                    _ = tasks.create_task(_run_outbox(peer, agent, stop, poll_s=config.poll_s))
            _ = await stop.wait()
            await stop_health_server(server)
            if peer is not None:
                await stop_health_server(peer.server)
            for signal in wake.pending.values():
                signal.set()


async def _run_inbox(
    turns: OwnerTurnExecutor,
    agent: UUID,
    wake: asyncio.Event,
    stop: asyncio.Event,
    *,
    poll_s: float,
) -> None:
    while not stop.is_set():
        wake.clear()
        with suppress(AgentFrozenError, NotCurrentOwnerError):
            if await turns.run_next(agent) is not None:
                continue
        if stop.is_set():
            return
        with suppress(TimeoutError):
            _ = await asyncio.wait_for(wake.wait(), timeout=poll_s)


@dataclass(frozen=True, slots=True)
class _PeerWorker:
    delivery: AgentMessageDelivery
    exchange: AgentMessagePeerExchange
    server: asyncio.Server


async def _start_peer(
    serving: AsyncExitStack,
    peer: PeerConfig | None,
    trust: ClusterTrust,
    writes: OwnerLocalWrites,
    home: Path,
    image: LoadedCommit,
) -> _PeerWorker | None:
    if peer is None:
        return None
    signer = Ed25519PrivateKey.from_private_bytes(read_node_key(peer.node_key_file, home=home))
    if signer.public_key().public_bytes_raw() != trust.require_active(writes.node.local_node):
        raise ValueError("node private key does not match the node's enrolled public key")
    endpoints = {node: _peer_endpoint(url) for node, url in peer.endpoints.items()}
    for node in endpoints:
        _ = trust.require_active(node)
    delivery = AgentMessageDelivery(writes, signer.sign)
    client = await serving.enter_async_context(httpx.AsyncClient(timeout=5.0, trust_env=False))
    exchange = AgentMessagePeerExchange(client, endpoints.__getitem__)
    peer_route = ("POST", AGENT_MESSAGE_PEER_PATH)
    server = await start_health_server(
        "owner_peer",
        peer.port,
        home=home,
        image=image,
        host=peer.host,
        extra_routes={peer_route: agent_message_peer_route(delivery)},
        body_limits={peer_route: MAX_AGENT_MESSAGE_PACKET_BYTES},
    )
    _ = serving.push_async_callback(stop_health_server, server)
    return _PeerWorker(delivery, exchange, server)


def _peer_endpoint(raw: str) -> httpx.URL:
    endpoint = httpx.URL(raw)
    if (
        endpoint.scheme not in {"http", "https"}
        or not endpoint.host
        or endpoint.path != "/"
        or endpoint.userinfo
        or endpoint.query
        or endpoint.fragment
    ):
        raise ValueError("peer endpoint must be an absolute base HTTP(S) URL")
    return endpoint


async def _run_outbox(
    peer: _PeerWorker, agent: UUID, stop: asyncio.Event, *, poll_s: float
) -> None:
    while not stop.is_set():
        _ = await peer.delivery.dispatch_pending(agent, peer.exchange)
        with suppress(TimeoutError):
            _ = await asyncio.wait_for(stop.wait(), timeout=poll_s)


def digest_local_token(token: str) -> str:
    return sha256(token.encode("ascii")).hexdigest()
