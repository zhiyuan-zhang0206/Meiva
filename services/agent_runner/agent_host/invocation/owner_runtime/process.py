import asyncio
import logging
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Protocol
from uuid import UUID

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from base.agents.inbox.owner_write import OriginPrincipal, machine_schedule_principal
from base.agents.to_user.owner_links import LinkedFilePolicy
from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import RuntimeDraft, TimelineHead
from base.clock import Clock
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.trust import ClusterTrust, body_digest
from base.daemon.health import start_health_server, stop_health_server
from base.daemon.schedules.occurrence import OccurrenceKey
from base.native_process.loaded_commit import LoadedCommit
from services.agent_runner.agent_host.invocation.agent_message_delivery import (
    AgentMessageDelivery,
)
from services.agent_runner.agent_host.invocation.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    MAX_AGENT_MESSAGE_PACKET_BYTES,
    AgentMessagePeerExchange,
    agent_message_peer_route,
    unconfigured_exchange,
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
from services.agent_runner.agent_host.invocation.provider.owner_turn import OwnerHarnessConfig
from services.agent_runner.agent_host.lifecycle.instance import HeldInstanceLock

from . import cluster_read as signed_directory
from .birth import ManagedBirthService, ManagedBirthState, fresh_agent, prepare_managed_birth
from .config import AgentConfig, ManagedBirthFacts, NodeConfig, PeerConfig
from .interactions.activity import OWNER_ACTIVITY_PATH, LocalOwnerActivity
from .interactions.questions import OwnerQuestions
from .owner_sdk import OwnerSDKServer, owner_sdk_socket_path, serve_owner_sdk
from .peer.agent_calls import AgentPeerCalls
from .peer.cluster_read import CLUSTER_READ_PEER_PATH, MAX_CLUSTER_READ_REQUEST_BYTES
from .peer.endpoint import peer_endpoint, resolve_peer_endpoint
from .peer.listener import PeerRoute, serve_peer_listener
from .peer.live_chat import LiveChatWatch
from .peer.machine_peer import MachineSchedulePeer, MachineScheduleReceiptUnavailableError
from .peer.machine_peer_wire import (
    MACHINE_LOOKUP,
    MACHINE_SUBMIT,
    MachineScheduleGrant,
    verify_machine_schedule_grant,
)
from .peer.operator_activity import OperatorActivity
from .peer.operator_relay import OperatorRelay, load_operator_grants
from .peer.operator_wire import MAX_OPERATOR_REQUEST, OPERATOR_PEER_PATH
from .peer.owner_status import LiveOwnerStatusPeer, owner_status
from .peer.queue_workers import QueueWake, monitor_residents, run_inbox, run_outbox, sweep_queues
from .provider_settings import harness_config, harness_configs_for, live_handoff_models
from .provision import ProvisionedNode, ensure_placement_directory, provision
from .routes import LocalRoutes, local_operator_routes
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
        sdk: OwnerSDKServer | None,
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
    managed_claude_credentials: bool = False
    linked_files: LinkedFilePolicy | None = None


def _owner_turns(
    writes: OwnerLocalWrites,
    process: OwnerProcess,
    home: Path,
    harness_configs: Mapping[UUID, OwnerHarnessConfig],
    active: set[UUID],
    harness: OwnerHarnessAdapter,
    sdk: OwnerSDKServer | None,
    watch: LiveChatWatch | None,
    activity: LocalOwnerActivity,
) -> tuple[OwnerTurnExecutor, dict[UUID, Harness]]:
    native = {agent: graph for agent, graph in process.native.items() if agent in active}
    if active != harness_configs.keys() | native.keys():
        raise RuntimeError("An active agent is missing its configured runtime")

    async def execute(request: OwnerTurnInput) -> OwnerTurnResult:
        graph = native.get(request.inbound.receipt.agent)
        if graph is None:
            if watch is None:
                return await harness.run_turn(request)
            receipt = request.inbound.receipt
            publish = watch.publish

            def draft(block: int, index: int, text: str) -> None:
                publish(
                    receipt.agent,
                    request.generation,
                    RuntimeDraft(
                        inbox_id=str(receipt.inbox_id), block=block, index=index, text=text
                    ),
                )

            return await harness.run_turn(
                request,
                draft=draft,
                on_work_step=lambda: timeline_changed(receipt.agent, request.generation),
            )
        return await graph.execute(
            turns,
            request,
            home=home,
            clock=process.clock,
            sdk=sdk if process.config.enable_sdk else None,
        )

    async def read_reply(agent: UUID, result: OwnerTurnResult) -> str:
        if result.harness == Harness.MEIVA.value:
            from services.agent_runner.agent_host.invocation.owner_native import (
                read_native_owner_reply,
            )

            return await asyncio.to_thread(read_native_owner_reply, writes, agent, result)
        return await harness.read_reply(agent, result)

    loop = asyncio.get_running_loop()

    def timeline_changed(agent: UUID, generation: int) -> None:
        if watch is not None:
            _ = loop.call_soon_threadsafe(watch.publish, agent, generation, TimelineHead())

    turns = OwnerTurnExecutor(
        writes,
        execute,
        process.clock.now,
        resolve_reply=read_reply,
        resolve_work_steps=harness.read_work_steps,
        resolve_input_timestamp=harness.read_input_timestamp,
        cooperative_cancel=native.__contains__,
        on_timeline_head=timeline_changed,
        observe_activity=activity.record,
    )
    provider_roster = {agent: entry.harness for agent, entry in harness_configs.items()}
    provider_roster.update(dict.fromkeys(native, Harness.MEIVA))
    return turns, provider_roster


def _start_live_chat(process: OwnerProcess, active: set[UUID]) -> LiveChatWatch | None:
    if process.read_nonce is None or not process.config.operator_peer_grants:
        return None
    return LiveChatWatch(active, process.read_nonce()[:32])


async def serve_owner(
    instance: HeldInstanceLock, process: OwnerProcess, stop: asyncio.Event
) -> None:
    home = instance.home
    managed = await asyncio.to_thread(
        prepare_managed_birth,
        process.config,
        home=home,
        uid=process.euid,
        deployment=process.image.sha,
    )
    if managed is not None:
        process = replace(process, config=managed.config)
    config = process.config
    active: set[UUID] = set()
    loop = asyncio.get_running_loop()
    inbox, outbox = QueueWake(loop), QueueWake(loop)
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
        inbox,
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
    harness_configs = harness_configs_for(
        config,
        home,
        process.environ,
        provisioned.local_agents,
        clock=process.clock.now,
        managed_claude_credentials=process.managed_claude_credentials,
    )
    async with AsyncExitStack() as serving:
        cluster_read = signed_directory.local_cluster_projection(
            config,
            writes.node,
            provisioned.aliases,
            provisioned.local_agents,
            euid=process.euid,
            has_nonce=process.read_nonce is not None,
        )
        peer = await _start_peer(
            serving,
            config.peer,
            provisioned.trust,
            writes,
            home,
            grants=grants,
            owner_uid=process.euid,
            wake_outbox=outbox.wake,
            cluster_read=cluster_read,
            nonce=process.read_nonce,
            clock=process.clock.now,
        )
        delivery = (
            peer.delivery
            if peer is not None
            else None
            if managed is None
            else AgentMessageDelivery(writes, managed.sign, outbox.wake)
        )
        watch = _start_live_chat(process, active)
        sdk = await _start_sdk(
            serving, process, writes, peer, home, provisioned.aliases, delivery, watch
        )
        harness, agy_background = _harness_runner(process, writes, harness_configs, sdk)
        _ = await serving.enter_async_context(harness.resident_scope())
        activity = LocalOwnerActivity(
            home / "turn-activity.sqlite3", config.node, process.darwin, process.clock.now
        )
        await asyncio.to_thread(activity.initialize)
        turns, provider_roster = _owner_turns(
            writes, process, home, harness_configs, active, harness, sdk, watch, activity
        )
        for agent in active:
            _ = await asyncio.to_thread(turns.recover, agent)
        await _run_live_services(
            home,
            process,
            managed,
            provisioned,
            writes,
            stop,
            active,
            known,
            inbox,
            outbox,
            operator,
            delivery,
            sdk,
            peer,
            harness,
            turns,
            provider_roster,
            agy_background,
            harness_configs,
            watch,
            activity,
        )


@dataclass(slots=True)
class _BirthWorkers:
    tasks: asyncio.TaskGroup
    process: OwnerProcess
    home: Path
    writes: OwnerLocalWrites
    stop: asyncio.Event
    active: set[UUID]
    known: set[OriginPrincipal]
    inbox: QueueWake
    outbox: QueueWake
    delivery: AgentMessageDelivery | None
    peer: "_PeerWorker | None"
    harness: OwnerHarnessAdapter
    turns: OwnerTurnExecutor
    roster: dict[UUID, Harness]
    births: dict[UUID, ManagedBirthFacts]

    def start(self, agent: UUID) -> None:
        poll_s = self.process.config.poll_s
        _ = self.tasks.create_task(
            run_inbox(self.turns, self.harness, agent, self.inbox.register(agent), self.stop)
        )
        if self.delivery is not None:
            exchange = unconfigured_exchange if self.peer is None else self.peer.exchange
            _ = self.tasks.create_task(
                run_outbox(
                    self.delivery,
                    exchange,
                    agent,
                    self.outbox.register(agent),
                    self.stop,
                    poll_s=poll_s,
                )
            )

    async def register(self, entry: AgentConfig) -> None:
        if entry.agent in self.active:
            return
        if self.stop.is_set():
            raise RuntimeError("Owner is stopping")
        facts = entry.managed_birth
        if facts is None:
            raise ValueError("New Agent has no permitted managed birth")
        settings = harness_config(
            self.process.config,
            self.home,
            entry,
            self.process.environ,
            clock=self.process.clock.now,
            managed_claude_credentials=self.process.managed_claude_credentials,
        )
        _ = await asyncio.to_thread(ensure_placement_directory, self.writes, entry.agent)
        await asyncio.to_thread(self.writes.activate, entry.agent, entry.chain())
        _ = await asyncio.to_thread(self.turns.recover, entry.agent)
        self.harness.register_birth(entry.agent, settings)
        self.roster[entry.agent] = entry.harness
        self.births[entry.agent] = facts
        self.known.add(OriginPrincipal(f"agent:{entry.agent}"))
        self.active.add(entry.agent)
        self.start(entry.agent)


async def _run_live_services(
    home: Path,
    process: OwnerProcess,
    managed: ManagedBirthState | None,
    provisioned: ProvisionedNode,
    writes: OwnerLocalWrites,
    stop: asyncio.Event,
    active: set[UUID],
    known: set[OriginPrincipal],
    inbox: QueueWake,
    outbox: QueueWake,
    operator: OriginPrincipal,
    delivery: AgentMessageDelivery | None,
    sdk: OwnerSDKServer | None,
    peer: "_PeerWorker | None",
    harness: OwnerHarnessAdapter,
    turns: OwnerTurnExecutor,
    provider_roster: dict[UUID, Harness],
    agy_background: OwnerAgyBackground,
    harness_configs: Mapping[UUID, OwnerHarnessConfig],
    watch: LiveChatWatch | None,
    activity: LocalOwnerActivity,
) -> None:
    config = process.config
    peer = _register_agent_calls(process, writes, turns, delivery, sdk, peer)
    births = {
        entry.agent: facts for entry in config.agents if (facts := entry.managed_birth) is not None
    }
    async with asyncio.TaskGroup() as tasks, AsyncExitStack() as listeners:
        workers = _BirthWorkers(
            tasks,
            process,
            home,
            writes,
            stop,
            active,
            known,
            inbox,
            outbox,
            delivery,
            peer,
            harness,
            turns,
            provider_roster,
            births,
        )
        birth_service = None
        if managed is not None:
            if sdk is None:
                raise ValueError("Managed child creation requires the local Owner SDK")
            birth_service = await asyncio.to_thread(
                ManagedBirthService,
                managed,
                writes,
                provisioned.trust,
                provisioned.aliases,
                process.clock.now,
                partial(fresh_agent, process.clock),
                workers.register,
                stop,
            )
            sdk.register_managed_births(birth_service)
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
            managed_births=births,
            lookup_number=None if birth_service is None else birth_service.lookup,
            watch=watch,
            workspaces={entry.agent: entry.workspace for entry in config.agents},
            linked_files=process.linked_files,
            questions=OwnerQuestions(writes, process.clock.now),
            prove_reconciliation=harness.prove_reconciliation,
        )
        models = live_handoff_models(harness_configs)
        operator_activity = OperatorActivity(
            writes, provider_roster, provisioned.aliases, harness.schedule_work, models
        )
        operator_relay = _operator_relay(
            process, writes, provisioned.trust, peer, local_routes, operator_activity
        )
        live_status = owner_status(
            config,
            home,
            process.euid,
            writes.read_membership_snapshot,
            process.clock.now,
            None if peer is None else peer.status,
        )
        if peer is not None:
            peer = replace(peer, status=live_status.peer)

        async def read_usage(raw: bytes) -> tuple[int, bytes, str]:
            return await activity.read(raw, turns.running_count)

        server = await start_health_server(
            "agent_host",
            config.port,
            home=home,
            image=process.image,
            auth_digests=frozenset({process.local_token_digest}),
            extra_routes={
                **local_operator_routes(local_routes, delivery, operator_relay),
                ("POST", OWNER_ACTIVITY_PATH): read_usage,
                **live_status.routes(),
            },
        )
        _ = listeners.push_async_callback(stop_health_server, server)
        _log.info("Owner-local agent host ready on 127.0.0.1:%s", config.port)
        for agent in active:
            workers.start(agent)
        _ = tasks.create_task(sweep_queues(inbox, outbox, stop))
        _ = tasks.create_task(monitor_residents(harness, stop, poll_s=config.poll_s))
        start_schedule_tasks(
            tasks,
            writes,
            config,
            process.schedules,
            process.clock.now,
            {agent: entry.workspace for agent, entry in harness_configs.items()},
            stop,
            delivery=delivery,
            sdk=sdk,
            machine_peer=None if peer is None else peer.machine,
        )
        _start_peer_workers(tasks, peer, home, process, stop, operator=operator_relay)
        _ = await stop.wait()
        await listeners.aclose()
        inbox.stop()
        outbox.stop()


def _operator_relay(
    process: OwnerProcess,
    writes: OwnerLocalWrites,
    trust: ClusterTrust,
    peer: "_PeerWorker | None",
    routes: LocalRoutes,
    activity: OperatorActivity,
) -> OperatorRelay | None:
    config = process.config
    if not config.operator_peer_grants:
        return None
    grants = load_operator_grants(
        tuple(grant.evidence() for grant in config.operator_peer_grants), trust, node=config.node
    )
    if (peer is None or process.read_nonce is None) and any(
        grant.ingress != grant.audience for grant in grants
    ):
        raise ValueError("Remote operator relay needs an enrolled peer listener and request nonce")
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
        activity.read,
    )


def _start_peer_workers(
    tasks: asyncio.TaskGroup,
    peer: "_PeerWorker | None",
    home: Path,
    process: OwnerProcess,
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
    if peer.machine is not None and process.config.machine_schedules is not None:
        _ = tasks.create_task(peer.machine.reconcile_until_stop(peer.exchange, stop, poll_s=poll_s))


async def _start_sdk(
    serving: AsyncExitStack,
    process: OwnerProcess,
    writes: OwnerLocalWrites,
    peer: "_PeerWorker | None",
    home: Path,
    aliases: LegacyAgentAliases | None,
    delivery: AgentMessageDelivery | None,
    watch: LiveChatWatch | None,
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
        delivery,
        aliases,
        sender,
        directory,
        OwnerQuestions(writes, process.clock.now),
        None
        if watch is None
        else lambda agent, generation: watch.publish(agent, generation, TimelineHead()),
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
    agy_homes = {
        agent: entry.provider_home
        for agent, entry in configs.items()
        if entry.harness is Harness.ANTIGRAVITY
    }
    background = OwnerAgyBackground(writes, process.clock.now, agy_homes)
    return OwnerHarnessAdapter(
        configs,
        writes,
        clock=process.clock,
        background=background,
        register_tools=sdk.tools if sdk is not None and process.config.enable_sdk else None,
    ), background


@dataclass(frozen=True, slots=True)
class _PeerWorker:
    delivery: AgentMessageDelivery
    exchange: AgentMessagePeerExchange
    config: PeerConfig
    sign: Callable[[bytes], bytes]
    machine: MachineSchedulePeer | None
    cluster_read: signed_directory.ClusterReadPeer | None = None
    status: LiveOwnerStatusPeer | None = None
    agent_calls: AgentPeerCalls | None = None


async def _start_peer(
    serving: AsyncExitStack,
    peer: PeerConfig | None,
    trust: ClusterTrust,
    writes: OwnerLocalWrites,
    home: Path,
    *,
    grants: Mapping[str, MachineScheduleGrant],
    owner_uid: int,
    wake_outbox: Callable[[UUID], None],
    cluster_read: signed_directory.LocalClusterProjection | None = None,
    nonce: Callable[[], str] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> _PeerWorker | None:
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
        httpx.AsyncClient(timeout=_PEER_TIMEOUT_S, trust_env=False)
    )
    exchange = AgentMessagePeerExchange(
        client, endpoints.__getitem__, partial(resolve_peer_endpoint, peer)
    )
    machine = None if not grants else MachineSchedulePeer(writes, signer.sign, grants)
    reads = None
    if cluster_read is not None and nonce is not None:
        reads = signed_directory.cluster_read_peer(cluster_read, exchange, signer.sign, nonce)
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
    return _PeerWorker(delivery, exchange, peer, signer.sign, machine, reads, status)


async def _serve_peer_listener(
    peer: _PeerWorker,
    home: Path,
    image: LoadedCommit,
    stop: asyncio.Event,
    *,
    poll_s: float,
    operator: OperatorRelay | None,
) -> None:
    calls = peer.agent_calls
    handler = agent_message_peer_route(
        peer.delivery,
        additional_receiver=None if peer.machine is None else peer.machine.receive,
        additional_actions=frozenset({MACHINE_SUBMIT, MACHINE_LOOKUP}),
        agent_call=None if calls is None else calls.peer_handler(),
    )
    routes = (
        PeerRoute(AGENT_MESSAGE_PEER_PATH, handler, MAX_AGENT_MESSAGE_PACKET_BYTES),
        None
        if peer.cluster_read is None
        else PeerRoute(
            CLUSTER_READ_PEER_PATH, peer.cluster_read.route, MAX_CLUSTER_READ_REQUEST_BYTES
        ),
        None
        if operator is None
        else PeerRoute(OPERATOR_PEER_PATH, operator.receive, MAX_OPERATOR_REQUEST),
        *(() if peer.status is None else peer.status.routes()),
    )
    await serve_peer_listener(peer.config, home, image, stop, routes, poll_s=poll_s)


def _register_agent_calls(
    process: OwnerProcess,
    writes: OwnerLocalWrites,
    turns: OwnerTurnExecutor,
    delivery: AgentMessageDelivery | None,
    sdk: OwnerSDKServer | None,
    peer: _PeerWorker | None,
) -> _PeerWorker | None:
    if sdk is None or not process.config.enable_sdk or process.read_nonce is None:
        return peer
    agent_calls = AgentPeerCalls(
        writes, turns, process.read_nonce, delivery, None if peer is None else peer.exchange
    )
    sdk.register_peer_calls(agent_calls)
    return None if peer is None else replace(peer, agent_calls=agent_calls)


def digest_local_token(token: str) -> str:
    return sha256(token.encode("ascii")).hexdigest()
