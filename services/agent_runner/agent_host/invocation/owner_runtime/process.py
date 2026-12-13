import asyncio
import errno
import logging
import socket
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field
from functools import partial
from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path
from typing import Protocol
from uuid import UUID

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    NotCurrentOwnerError,
    OriginPrincipal,
    machine_schedule_principal,
)
from base.api_contracts.agent_contract import Harness
from base.clock import Clock
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.trust import ClusterTrust, body_digest
from base.daemon.health import RouteHandler, start_health_server, stop_health_server
from base.daemon.schedules.occurrence import OccurrenceKey
from base.native_process.loaded_commit import LoadedCommit
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    MAX_AGENT_MESSAGE_PACKET_BYTES,
    AgentMessagePeerExchange,
    agent_message_peer_route,
)
from services.agent_runner.agent_host.invocation.external.owner_agy_background import (
    OwnerAgyBackground,
)
from services.agent_runner.agent_host.invocation.external.owner_harness import OwnerHarnessAdapter
from services.agent_runner.agent_host.invocation.owner_boot import OwnerLocalBoot
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnInput,
    OwnerTurnResult,
)
from services.agent_runner.agent_host.invocation.provider.agy_mcp_workspace import (
    PinnedWorkspaceRead,
)
from services.agent_runner.agent_host.invocation.provider.owner_turn import OwnerHarnessConfig
from services.agent_runner.agent_host.lifecycle.instance import HeldInstanceLock

from .cluster_read import ClusterReadPeer, LocalClusterProjection, cluster_read_peer
from .config import (
    NodeConfig,
    PeerConfig,
    read_node_key,
    require_executable,
    require_external_directory,
)
from .owner_sdk import OwnerSDKServer, owner_sdk_socket_path, serve_owner_sdk
from .peer.cluster_read import CLUSTER_READ_PEER_PATH, MAX_CLUSTER_READ_REQUEST_BYTES
from .peer.machine_peer import MachineSchedulePeer, MachineScheduleReceiptUnavailableError
from .peer.machine_peer_wire import (
    MACHINE_LOOKUP,
    MACHINE_SUBMIT,
    MachineScheduleGrant,
    verify_machine_schedule_grant,
)
from .peer.operator_relay import OperatorRelay, load_operator_grants
from .peer.operator_wire import MAX_OPERATOR_REQUEST, OPERATOR_PEER_PATH
from .provision import ProvisionedNode, provision
from .routes import LocalRoutes, RouteMap
from .schedules import ScheduleLaunch, start_schedule_tasks

_log = logging.getLogger(__name__)
_SQLITE_TIMEOUT_S = 5.0
_PEER_TIMEOUT_S = 5.0


class _NativeTurnGraph(Protocol):
    async def execute(
        self,
        executor: OwnerTurnExecutor,
        request: OwnerTurnInput,
        *,
        home: Path,
        clock: Clock,
        timeout_s: float,
    ) -> OwnerTurnResult: ...


@dataclass(frozen=True, slots=True)
class OwnerProcess:
    config: NodeConfig
    image: LoadedCommit
    local_token_digest: str
    environ: Mapping[str, str] = field(repr=False)
    darwin: bool
    clock: Clock
    schedules: ScheduleLaunch
    euid: int
    pid: int
    native: Mapping[UUID, _NativeTurnGraph]
    read_nonce: Callable[[], str] | None = None


@dataclass(frozen=True, slots=True)
class _WakeAgents:
    loop: asyncio.AbstractEventLoop
    pending: Mapping[UUID, asyncio.Event]

    def wake(self, agent: UUID) -> None:
        signal = self.pending.get(agent)
        if signal is not None:
            _ = self.loop.call_soon_threadsafe(signal.set)


def _harness_configs(
    process: OwnerProcess, home: Path, provisioned: ProvisionedNode
) -> dict[UUID, OwnerHarnessConfig]:
    config = process.config
    result: dict[UUID, OwnerHarnessConfig] = {}
    for entry in config.agents:
        if entry.agent not in provisioned.local_agents or entry.native is not None:
            continue
        executable, provider_home = config.provider_for(entry)
        result[entry.agent] = OwnerHarnessConfig(
            harness=entry.harness,
            workspace=require_external_directory(entry.workspace, home=home),
            environ=process.environ,
            executable=require_executable(executable),
            provider_home=require_external_directory(provider_home, home=home),
            model=entry.model,
            reasoning_effort=entry.reasoning_effort,
            initial_session_id=provisioned.initial_sessions.get(entry.agent),
            antigravity_workspace_reads={
                name: PinnedWorkspaceRead(read.path, bytes.fromhex(read.sha256))
                for name, read in entry.antigravity_workspace_reads.items()
            },
        )
    return result


def _owner_turns(
    writes: OwnerLocalWrites,
    process: OwnerProcess,
    home: Path,
    harness_configs: Mapping[UUID, OwnerHarnessConfig],
    active: set[UUID],
    harness: OwnerHarnessAdapter,
) -> tuple[OwnerTurnExecutor, dict[UUID, Harness]]:
    timeout = process.config.turn_timeout_s
    native = {agent: graph for agent, graph in process.native.items() if agent in active}
    if active != harness_configs.keys() | native.keys():
        raise RuntimeError("An active agent is missing its configured runtime")

    async def execute(request: OwnerTurnInput) -> OwnerTurnResult:
        graph = native.get(request.inbound.receipt.agent)
        if graph is None:
            return await harness.run_turn(request)
        return await graph.execute(
            turns,
            request,
            home=home,
            clock=process.clock,
            timeout_s=timeout,
        )

    async def read_reply(agent: UUID, result: OwnerTurnResult) -> str:
        if result.harness == Harness.MEIVA.value:
            from services.agent_runner.agent_host.invocation.owner_native import (
                read_native_owner_reply,
            )

            return await asyncio.to_thread(read_native_owner_reply, writes, agent, result)
        return await harness.read_reply(agent, result)

    turns = OwnerTurnExecutor(
        writes,
        execute,
        process.clock.now,
        resolve_reply=read_reply,
        cooperative_cancel=native.__contains__,
    )
    provider_roster = {agent: entry.harness for agent, entry in harness_configs.items()}
    provider_roster.update(dict.fromkeys(native, Harness.MEIVA))
    return turns, provider_roster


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
    known = {OriginPrincipal(f"agent:{entry.agent}") for entry in (*config.agents, *config.routes)}
    known.add(operator)
    if config.machine_schedules is not None:
        known.add(machine_schedule_principal(config.node))
    remote_machines: set[tuple[OriginPrincipal, UUID]] = set()

    def admit(principal: OriginPrincipal, agent: UUID) -> bool:
        return agent in active and (principal in known or (principal, agent) in remote_machines)

    boot = OwnerLocalBoot(
        MembershipLog(config.cluster, bytes.fromhex(config.operator_key), config.genesis_digest),
        _SQLITE_TIMEOUT_S,
        admit,
        wake,
        lambda _: {},
    )
    writes = boot.open_writer(instance, local_node=config.node, darwin=process.darwin)
    provisioned = await asyncio.to_thread(provision, writes, config, home=home, euid=process.euid)
    grants = _machine_grants(config, provisioned.trust)
    remote_machines.update(
        (machine_schedule_principal(grant.source), grant.target)
        for grant in grants.values()
        if grant.audience == config.node
    )
    active.update(provisioned.local_agents)
    harness_configs = _harness_configs(process, home, provisioned)
    async with AsyncExitStack() as serving:
        cluster_read = _local_cluster_projection(process, writes, provisioned)
        peer = await _start_peer(
            serving,
            config.peer,
            provisioned.trust,
            writes,
            home,
            grants=grants,
            cluster_read=cluster_read,
            nonce=process.read_nonce,
        )
        delivery = None if peer is None else peer.delivery
        sdk = await _start_sdk(serving, process, writes, peer, home, provisioned.aliases)
        harness, agy_background = _harness_runner(process, writes, harness_configs, sdk)
        _ = await serving.enter_async_context(harness.resident_scope())
        turns, provider_roster = _owner_turns(
            writes, process, home, harness_configs, active, harness
        )
        for agent in active:
            _ = await asyncio.to_thread(turns.recover, agent)
        local_routes = LocalRoutes(
            writes,
            turns,
            provider_roster,
            operator,
            config.history_receipts(),
            process.euid,
            config.history_reference_receipts(),
            config.blocked_history_receipts(),
            agy_background,
            aliases=provisioned.aliases,
        )
        operator_relay = _operator_relay(process, writes, provisioned.trust, peer, local_routes)
        server = await start_health_server(
            "agent_host",
            config.port,
            home=home,
            image=process.image,
            auth_digests=frozenset({process.local_token_digest}),
            extra_routes=_local_operator_routes(local_routes, delivery, operator_relay),
        )
        listeners = await serving.enter_async_context(AsyncExitStack())
        _ = listeners.push_async_callback(stop_health_server, server)
        _log.info("Owner-local agent host ready on 127.0.0.1:%s", config.port)

        async with asyncio.TaskGroup() as tasks:
            start_schedule_tasks(
                tasks,
                writes,
                config,
                process.schedules,
                process.clock.now,
                {agent: harness.workspace for agent, harness in harness_configs.items()},
                stop,
                delivery=delivery,
                sdk=sdk,
                machine_peer=None if peer is None else peer.machine,
            )
            for agent in active:
                _ = tasks.create_task(
                    _run_inbox(
                        turns, harness, agent, wake.pending[agent], stop, poll_s=config.poll_s
                    )
                )
            _start_peer_workers(tasks, peer, home, process, active, stop, operator=operator_relay)
            _ = await stop.wait()
            await listeners.aclose()
            for signal in wake.pending.values():
                signal.set()


def _local_operator_routes(
    routes: LocalRoutes, delivery: AgentMessageDelivery | None, relay: OperatorRelay | None
) -> RouteMap:
    if relay is None:
        return {
            **routes.build(delivery),
            ("POST", "/owner-local/operator-scoped"): routes.refuse_scoped_operator,
        }
    return {
        **routes.build(delivery, operator=relay.forward, operator_roster=relay.live_roster),
        ("POST", "/owner-local/operator-scoped"): relay.scoped,
    }


def _local_cluster_projection(
    process: OwnerProcess, writes: OwnerLocalWrites, provisioned: ProvisionedNode
) -> LocalClusterProjection | None:
    config = process.config
    if config.cluster_read is None:
        return None
    if provisioned.aliases is None or process.read_nonce is None:
        raise ValueError("cluster reads require verified aliases and process randomness")
    return LocalClusterProjection(
        writes.node,
        config.cluster_read,
        provisioned.aliases,
        config.agents,
        frozenset(item.agent for item in (*config.agents, *config.routes)),
        provisioned.local_agents,
        process.euid,
    )


def _operator_relay(
    process: OwnerProcess,
    writes: OwnerLocalWrites,
    trust: ClusterTrust,
    peer: "_PeerWorker | None",
    routes: LocalRoutes,
) -> OperatorRelay | None:
    config = process.config
    if not config.operator_peer_grants:
        return None
    grants = load_operator_grants(
        tuple(grant.evidence() for grant in config.operator_peer_grants), trust, node=config.node
    )
    remote = any(grant.ingress != grant.audience for grant in grants)
    if remote and (peer is None or process.read_nonce is None):
        raise ValueError(
            "operator relay requires the enrolled peer listener and request randomness"
        )
    if peer is not None and any(
        grant.ingress == config.node
        and grant.audience != config.node
        and grant.audience not in peer.config.endpoints
        for grant in grants
    ):
        raise ValueError("operator relay grant has no enrolled peer endpoint")
    return OperatorRelay(
        writes,
        routes.apply_operator,
        grants,
        None if peer is None else peer.exchange,
        None if peer is None else peer.sign,
        process.read_nonce,
        process.clock.now,
        routes.operator_activity,
    )


def _start_peer_workers(
    tasks: asyncio.TaskGroup,
    peer: "_PeerWorker | None",
    home: Path,
    process: OwnerProcess,
    active: set[UUID],
    stop: asyncio.Event,
    *,
    operator: OperatorRelay | None,
) -> None:
    if peer is None:
        return
    poll_s = process.config.poll_s
    _ = tasks.create_task(
        _serve_peer_listener(peer, home, process.image, stop, poll_s=poll_s, operator=operator)
    )
    for agent in active:
        _ = tasks.create_task(_run_outbox(peer, agent, stop, poll_s=poll_s))
    if peer.machine is not None and process.config.machine_schedules is not None:
        _ = tasks.create_task(
            _reconcile_machine_sends(peer.machine, peer.exchange, stop, poll_s=poll_s)
        )


async def _start_sdk(
    serving: AsyncExitStack,
    process: OwnerProcess,
    writes: OwnerLocalWrites,
    peer: "_PeerWorker | None",
    home: Path,
    aliases: LegacyAgentAliases | None,
) -> OwnerSDKServer | None:
    targets = process.config.approved_schedule_targets()
    directory = None if peer is None or peer.cluster_read is None else peer.cluster_read.directory
    if not (process.config.enable_sdk or targets or directory is not None):
        return None
    if targets and (
        aliases is None or any(aliases.by_alias.get(item.alias) != item.agent for item in targets)
    ):
        raise ValueError("schedule message target differs from the verified legacy alias")
    machine = None if peer is None else peer.machine
    _require_machine_routes(process.config, machine)
    sender = (
        None
        if peer is None or machine is None
        else partial(_send_machine_schedule, machine, peer.exchange, asyncio.get_running_loop())
    )
    authority = OwnerSDKServer(
        owner_sdk_socket_path(home, serving),
        process.schedules.interpreter,
        process.pid,
        writes,
        None if peer is None else peer.delivery,
        aliases,
        sender,
        directory,
    )
    return await serving.enter_async_context(serve_owner_sdk(authority, euid=process.euid))


def _machine_grants(config: NodeConfig, trust: ClusterTrust) -> dict[str, MachineScheduleGrant]:
    grants: dict[str, MachineScheduleGrant] = {}
    routes: set[tuple[str, int, UUID]] = set()
    for document in config.machine_schedule_peer_grants:
        payload, signature = document.evidence()
        grant = verify_machine_schedule_grant(trust, payload, signature)
        route = grant.source, grant.schedule, grant.target
        if config.node not in {grant.source, grant.audience} or route in routes:
            raise ValueError("machine schedule grants must have a unique route involving this node")
        routes.add(route)
        grants[body_digest(payload)] = grant
    return grants


def _require_machine_routes(config: NodeConfig, peer: MachineSchedulePeer | None) -> None:
    machine = config.machine_schedules
    if machine is None:
        return
    local = {entry.agent for entry in config.agents}
    for sid, targets in machine.schedule_message_targets.items():
        for target in targets:
            grant = None if peer is None else peer.approved_route(sid, target.agent)
            if (target.agent in local) == (grant is not None):
                raise ValueError(
                    "machine schedule target requires one local or signed remote route"
                )


def _send_machine_schedule(
    machine: MachineSchedulePeer,
    exchange: AgentMessagePeerExchange,
    loop: asyncio.AbstractEventLoop,
    slot: OccurrenceKey,
    target: UUID,
    caller_birth: str,
    ordinal: int,
    content: str,
) -> bool:
    grant = machine.approved_route(slot.schedule_id, target)
    if grant is None:
        return False
    task = asyncio.run_coroutine_threadsafe(
        machine.send(grant, slot, caller_birth, ordinal, content, exchange), loop
    )
    try:
        task.result(timeout=_PEER_TIMEOUT_S)
    except TimeoutError:
        _ = task.cancel()
        raise MachineScheduleReceiptUnavailableError(
            "machine schedule receipt remains unknown"
        ) from None
    return True


def _harness_runner(
    process: OwnerProcess,
    writes: OwnerLocalWrites,
    configs: Mapping[UUID, OwnerHarnessConfig],
    sdk: OwnerSDKServer | None,
) -> tuple[OwnerHarnessAdapter, OwnerAgyBackground]:
    background = OwnerAgyBackground(
        writes,
        process.clock.now,
        {
            agent: entry.provider_home
            for agent, entry in configs.items()
            if entry.harness is Harness.ANTIGRAVITY
        },
    )
    return OwnerHarnessAdapter(
        configs,
        timeout_seconds=process.config.turn_timeout_s,
        clock=process.clock,
        background=background,
        register_tools=sdk.tools if sdk is not None and process.config.enable_sdk else None,
    ), background


async def _run_inbox(
    turns: OwnerTurnExecutor,
    harness: OwnerHarnessAdapter,
    agent: UUID,
    wake: asyncio.Event,
    stop: asyncio.Event,
    *,
    poll_s: float,
) -> None:
    while not stop.is_set():
        wake.clear()
        with suppress(AgentFrozenError, NotCurrentOwnerError):
            await harness.quiesce_frozen(agent)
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
    config: PeerConfig
    sign: Callable[[bytes], bytes]
    machine: MachineSchedulePeer | None
    cluster_read: ClusterReadPeer | None = None


async def _start_peer(
    serving: AsyncExitStack,
    peer: PeerConfig | None,
    trust: ClusterTrust,
    writes: OwnerLocalWrites,
    home: Path,
    *,
    grants: Mapping[str, MachineScheduleGrant],
    cluster_read: LocalClusterProjection | None = None,
    nonce: Callable[[], str] | None = None,
) -> _PeerWorker | None:
    if peer is None:
        return None
    signer = Ed25519PrivateKey.from_private_bytes(read_node_key(peer.node_key_file, home=home))
    if signer.public_key().public_bytes_raw() != trust.require_active(writes.node.local_node):
        raise ValueError("node private key does not match the node's enrolled public key")
    endpoints = {node: _peer_endpoint(url, peer) for node, url in peer.endpoints.items()}
    for node in endpoints:
        _ = trust.require_active(node)
    delivery = AgentMessageDelivery(writes, signer.sign)
    client = await serving.enter_async_context(
        httpx.AsyncClient(timeout=_PEER_TIMEOUT_S, trust_env=False)
    )
    exchange = AgentMessagePeerExchange(
        client, endpoints.__getitem__, partial(_resolve_peer_endpoint, peer)
    )
    machine = None if not grants else MachineSchedulePeer(writes, signer.sign, grants)
    reads = None
    if cluster_read is not None and nonce is not None:
        reads = cluster_read_peer(cluster_read, exchange, signer.sign, nonce)
    return _PeerWorker(delivery, exchange, peer, signer.sign, machine, reads)


async def _serve_peer_listener(
    peer: _PeerWorker,
    home: Path,
    image: LoadedCommit,
    stop: asyncio.Event,
    *,
    poll_s: float,
    operator: OperatorRelay | None,
) -> None:
    peer_route = ("POST", AGENT_MESSAGE_PEER_PATH)
    handler = agent_message_peer_route(
        peer.delivery,
        additional_receiver=None if peer.machine is None else peer.machine.receive,
        additional_actions=frozenset({MACHINE_SUBMIT, MACHINE_LOOKUP}),
    )
    routes: dict[tuple[str, str], RouteHandler] = {peer_route: handler}
    limits: dict[tuple[str, str], int] = {peer_route: MAX_AGENT_MESSAGE_PACKET_BYTES}
    if peer.cluster_read is not None:
        read_route = ("POST", CLUSTER_READ_PEER_PATH)
        routes[read_route] = peer.cluster_read.route
        limits[read_route] = MAX_CLUSTER_READ_REQUEST_BYTES
    if operator is not None:
        operator_route = ("POST", OPERATOR_PEER_PATH)
        routes[operator_route] = operator.receive
        limits[operator_route] = MAX_OPERATOR_REQUEST
    waiting_for_interface = False
    while not stop.is_set():
        try:
            server = await start_health_server(
                "owner_peer",
                peer.config.port,
                home=home,
                image=image,
                host=peer.config.host,
                extra_routes=routes,
                body_limits=limits,
            )
        except OSError as exc:
            # meiva:link services/agent_runner/agent_host/lifecycle/docs/owner-local.md
            if exc.errno not in {None, errno.EADDRNOTAVAIL}:
                raise
            if not waiting_for_interface:
                _log.warning("Peer listener is waiting for its configured interface")
                waiting_for_interface = True
            with suppress(TimeoutError):
                _ = await asyncio.wait_for(stop.wait(), timeout=poll_s)
        else:
            try:
                _ = await stop.wait()
            finally:
                await stop_health_server(server)
            return


def _peer_endpoint(raw: str, peer: PeerConfig) -> httpx.URL:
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
    if endpoint.scheme == "http":
        try:
            address = ip_address(endpoint.host)
        except ValueError:
            if endpoint.host != "localhost" and peer.protected_peer_network is None:
                raise ValueError("Plaintext peer DNS requires a protected peer network") from None
        else:
            if not peer.admits_plaintext(address):
                raise ValueError("Plaintext peer endpoint is outside the protected peer network")
    return endpoint


async def _resolve_peer_endpoint(peer: PeerConfig, endpoint: httpx.URL) -> httpx.URL:
    if endpoint.scheme == "https":
        return endpoint
    if endpoint.host == "localhost":
        return endpoint.copy_with(host="127.0.0.1")
    loop = asyncio.get_running_loop()
    try:
        results = await loop.getaddrinfo(
            endpoint.host, endpoint.port or 80, type=socket.SOCK_STREAM
        )
    except socket.gaierror as exc:
        raise ConnectionError("Plaintext peer endpoint cannot be resolved") from exc
    for _, _, _, _, address_info in results:
        address = ip_address(address_info[0])
        if peer.admits_plaintext(address):
            return endpoint.copy_with(host=str(address))
    raise ConnectionError(
        "Plaintext peer endpoint has no address inside the protected peer network"
    )


async def _run_outbox(
    peer: _PeerWorker, agent: UUID, stop: asyncio.Event, *, poll_s: float
) -> None:
    while not stop.is_set():
        _ = await peer.delivery.dispatch_pending(agent, peer.exchange)
        with suppress(TimeoutError):
            _ = await asyncio.wait_for(stop.wait(), timeout=poll_s)


async def _reconcile_machine_sends(
    machine: MachineSchedulePeer,
    exchange: AgentMessagePeerExchange,
    stop: asyncio.Event,
    *,
    poll_s: float,
) -> None:
    while not stop.is_set():
        await machine.reconcile_pending(exchange)
        with suppress(TimeoutError):
            _ = await asyncio.wait_for(stop.wait(), timeout=max(poll_s, 1.0))


def digest_local_token(token: str) -> str:
    return sha256(token.encode("ascii")).hexdigest()
