import asyncio
import logging
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Protocol
from uuid import UUID

from base.agents.inbox.owner_write import OriginPrincipal, machine_schedule_principal
from base.agents.to_user.owner_links import LinkedFilePolicy
from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import RuntimeDraft, TimelineHead
from base.clock import Clock
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.daemon.health import start_health_server, stop_health_server
from base.native_process.loaded_commit import LoadedCommit
from base.paths import memory_dir
from services.agent_runner.agent_host.lifecycle.instance import HeldInstanceLock
from services.agent_runner.browser_http.server import (
    BrowserListenerConfig,
    maybe_start_browser_server,
)

from ..agent_message_delivery import AgentMessageDelivery
from ..agent_message_http import unconfigured_exchange
from ..owner_boot import OwnerLocalBoot
from ..owner_local import OwnerLocalWrites
from ..owner_turn import OwnerTurnExecutor
from ..owner_turn_types import OwnerTurnInput, OwnerTurnRecord, OwnerTurnResult
from ..provider.owner_turn import OwnerHarnessConfig
from .birth import ManagedBirthService, ManagedBirthState, fresh_agent, prepare_managed_birth
from .config import AgentConfig, ManagedBirthFacts, NodeConfig
from .interactions.activity import OWNER_ACTIVITY_PATH, LocalOwnerActivity
from .interactions.external_mcp_bridge import HostExternalMcpBridge, build_external_mcp_router
from .interactions.external_mcp_ops import HostDeliverFn
from .interactions.owner_shells import OwnerShells
from .interactions.questions import OwnerQuestions
from .interactions.runtime_overrides import (
    RUNTIME_PATH,
    RuntimeHarnesses,
    RuntimeStore,
    open_runtime_harnesses,
    runtime_route,
)
from .interactions.steps import OwnerSteps
from .interactions.timeline_turn import timeline_sender_lookup
from .interactions.usage_ledger import OwnerUsageLedgerService, build_usage_ledger
from .owner_sdk import OwnerSDKServer, owner_sdk_socket_path, serve_owner_sdk
from .peer.agent_calls import AgentPeerCalls
from .peer.live_chat import LiveChatWatch
from .peer.operator_activity import OperatorActivity, WorkerIdentity, managed_worker
from .peer.operator_relay import OperatorRelay, configure_operator_peers
from .peer.operator_roster import OperatorWorkersPeer
from .peer.owner_status import owner_status
from .peer.peer_worker import PeerWorker, serve_peer_worker, start_peer_worker
from .peer.queue_workers import QueueWake, run_outbox, sweep_queues
from .provider_settings import harness_config, harness_configs_for, initial_known_principals
from .provision import ProvisionedNode, ensure_placement_directory, provision
from .routes import LocalRoutes, local_operator_routes, operator_worker_identities
from .schedules import (
    ScheduleLaunch,
    machine_grants,
    require_machine_routes,
    send_machine_schedule,
    start_schedule_tasks,
)

_log = logging.getLogger(__name__)
_SQLITE_TIMEOUT_S = 5.0
_PEER_TIMEOUT_S = 5.0


def _available_harnesses(config: NodeConfig) -> tuple[str, ...]:
    return tuple(
        h.value for h in Harness if h is Harness.MEIVA or config.executable_for(h) is not None
    )


def _resolve_memory_root(home: Path, user_home: Path) -> Path:
    local_mem = home / "vault" / "memory"
    if local_mem.is_dir():
        return local_mem
    user_mem = user_home / ".meiva" / "vault" / "memory"
    if user_mem.is_dir():
        return user_mem
    return memory_dir(home=home)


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
    browser: BrowserListenerConfig | None = None
    user_home: Path = field(kw_only=True)


def _owner_turns(
    writes: OwnerLocalWrites,
    process: OwnerProcess,
    home: Path,
    active: set[UUID],
    harness: RuntimeHarnesses,
    sdk: OwnerSDKServer | None,
    watch: LiveChatWatch | None,
    activity: LocalOwnerActivity,
    usage_ledger: OwnerUsageLedgerService,
) -> tuple[OwnerTurnExecutor, dict[UUID, Harness]]:
    native = {agent: graph for agent, graph in process.native.items() if agent in active}
    if active != harness.settings.keys() | native.keys():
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

    def observe_turn(agent: UUID, record: OwnerTurnRecord) -> None:
        activity.record(agent, record)
        usage_ledger.record_turn(agent, record)

    turns = OwnerTurnExecutor(
        writes,
        execute,
        process.clock.now,
        resolve_reply=read_reply,
        resolve_work_steps=harness.read_work_steps,
        resolve_input_timestamp=harness.read_input_timestamp,
        cooperative_cancel=native.__contains__,
        on_timeline_head=timeline_changed,
        observe_activity=observe_turn,
    )
    provider_roster = {agent: entry.harness for agent, entry in harness.settings.items()}
    provider_roster.update(dict.fromkeys(native, Harness.MEIVA))
    return turns, provider_roster


def _agent_harness(process: OwnerProcess, home: Path, entry: AgentConfig) -> OwnerHarnessConfig:
    return harness_config(
        process.config,
        home,
        entry,
        process.environ,
        user_home=process.user_home,
        clock=process.clock.now,
        managed_claude_credentials=process.managed_claude_credentials,
    )


def _start_live_chat(process: OwnerProcess, active: set[UUID]) -> LiveChatWatch | None:
    if process.read_nonce is None or not process.config.operator_peer_grants:
        return None
    return LiveChatWatch(active, process.read_nonce()[:32])


def _managed_births(config: NodeConfig) -> dict[UUID, ManagedBirthFacts]:
    return {
        entry.agent: facts for entry in config.agents if (facts := entry.managed_birth) is not None
    }


async def serve_owner(
    instance: HeldInstanceLock, process: OwnerProcess, stop: asyncio.Event
) -> None:
    home = instance.home
    managed = await asyncio.to_thread(
        prepare_managed_birth,
        process.config,
        home=home,
        uid=process.euid,
        user_home=process.user_home,
    )
    if managed is not None:
        process = replace(process, config=managed.config)
    config = process.config
    active: set[UUID] = set()
    loop = asyncio.get_running_loop()
    inbox, outbox = QueueWake(loop), QueueWake(loop)
    operator = OriginPrincipal(f"operator:{config.cluster}")
    known = initial_known_principals(config, operator)
    remote_machines: set[tuple[OriginPrincipal, UUID]] = set()

    def admit(principal: OriginPrincipal, agent: UUID) -> bool:
        return agent in active and (
            principal in known
            or (principal, agent) in remote_machines
            or principal.value.startswith("external:")
        )

    boot = OwnerLocalBoot(
        MembershipLog(config.cluster, bytes.fromhex(config.operator_key), config.genesis_digest),
        _SQLITE_TIMEOUT_S,
        admit,
        inbox,
        lambda _: {},
    )
    writes = boot.open_writer(instance, local_node=config.node, darwin=process.darwin)
    runtime = RuntimeStore(writes, config)
    resume_config = await asyncio.to_thread(runtime.load)
    provisioned = await asyncio.to_thread(
        provision, writes, resume_config, home=home, user_home=process.user_home, euid=process.euid
    )
    grants = machine_grants(config, provisioned.trust)
    remote_machines.update(
        (machine_schedule_principal(grant.source), grant.target)
        for grant in grants.values()
        if grant.audience == config.node
    )
    active.update(provisioned.local_agents)
    effective = [
        runtime.effective(e.agent, saved.pin)
        if e.agent in active and (saved := runtime.saved.get(e.agent)) is not None
        else e
        for e in config.agents
    ]
    harness_configs = harness_configs_for(
        config.model_copy(update={"agents": effective}),
        home,
        process.environ,
        active,
        user_home=process.user_home,
        clock=process.clock.now,
        managed_claude_credentials=process.managed_claude_credentials,
    )
    async with AsyncExitStack() as serving:
        peer = await start_peer_worker(
            serving,
            config.peer,
            provisioned.trust,
            writes,
            home,
            grants=grants,
            owner_uid=process.euid,
            wake_outbox=outbox.wake,
            timeout_s=_PEER_TIMEOUT_S,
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
        shells = OwnerShells(writes, home, process.clock.now, token_factory=process.read_nonce)
        steps = OwnerSteps(writes, process.clock.now)
        sdk = await _start_sdk(
            serving,
            process,
            writes,
            peer,
            home,
            provisioned.aliases,
            delivery,
            watch,
            shells,
            steps,
        )
        harness = await open_runtime_harnesses(
            runtime,
            harness_configs,
            partial(_agent_harness, process, home),
            process.clock,
            sdk.tools if sdk is not None and config.enable_sdk else None,
            serving,
        )
        activity = LocalOwnerActivity(
            home / "turn-activity.sqlite3", config.node, process.darwin, process.clock.now
        )
        await asyncio.to_thread(activity.initialize)
        births = _managed_births(config)
        usage_ledger = build_usage_ledger(
            config,
            home,
            writes,
            harness,
            provisioned.aliases,
            births,
            process.clock.now,
            user_home=process.user_home,
        )
        turns, provider_roster = _owner_turns(
            writes, process, home, active, harness, sdk, watch, activity, usage_ledger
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
            watch,
            activity,
            shells,
            births,
            usage_ledger,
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
    peer: PeerWorker | None
    harness: RuntimeHarnesses
    turns: OwnerTurnExecutor
    roster: dict[UUID, Harness]
    births: dict[UUID, ManagedBirthFacts]
    workers: dict[UUID, WorkerIdentity]

    def start(self, agent: UUID) -> None:
        poll_s = self.process.config.poll_s
        _ = self.tasks.create_task(
            self.harness.run_inbox(self.turns, agent, self.inbox.register(agent), self.stop)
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
        settings = self.harness.make_settings(entry)
        _ = await asyncio.to_thread(ensure_placement_directory, self.writes, entry.agent)
        await asyncio.to_thread(self.writes.activate, entry.agent, entry.chain())
        _ = await asyncio.to_thread(self.turns.recover, entry.agent)
        self.harness.register_birth(entry, settings)
        self.roster[entry.agent] = entry.harness
        self.births[entry.agent] = facts
        worker = managed_worker(facts, settings.model)
        if worker is not None:
            self.workers[entry.agent] = worker
        self.known.add(OriginPrincipal(f"agent:{entry.agent}"))
        if facts.parent is not None:
            self.known.add(OriginPrincipal(f"agent:{facts.parent}"))
        self.active.add(entry.agent)
        self.start(entry.agent)


def _peer_host_deliver(peer: PeerWorker | None) -> HostDeliverFn | None:
    if peer is None or peer.host_deliver is None:
        return None
    return peer.host_deliver.deliver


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
    peer: PeerWorker | None,
    harness: RuntimeHarnesses,
    turns: OwnerTurnExecutor,
    provider_roster: dict[UUID, Harness],
    watch: LiveChatWatch | None,
    activity: LocalOwnerActivity,
    shells: OwnerShells,
    births: dict[UUID, ManagedBirthFacts],
    usage_ledger: OwnerUsageLedgerService,
) -> None:
    config = process.config
    worker_identities = await asyncio.to_thread(
        operator_worker_identities,
        config,
        writes,
        provisioned.aliases,
        provider_roster,
        euid=process.euid,
    )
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
            worker_identities,
        )
        birth_service = await _start_birth_service(managed, sdk, provisioned, workers)
        peer = _register_agent_calls(
            process, writes, turns, delivery, sdk, peer, birth_service=birth_service, known=known
        )
        live_status = owner_status(
            config,
            home,
            process.euid,
            writes.read_membership_snapshot,
            process.clock.now,
            None if peer is None else peer.status,
            user_home=process.user_home,
        )
        if peer is not None:
            peer = replace(peer, status=live_status.peer)
        mcp_bridge, mcp_router = build_external_mcp_router(
            state_dir=home / "state",
            local_node=config.node,
            darwin=process.darwin,
            gateway_token_digest=process.local_token_digest
            if process.browser is None
            else process.browser.token_digest,
            clock=process.clock.now,
            allocate_uuid=partial(fresh_agent, process.clock),
            mint_secret=process.read_nonce or (lambda: str(fresh_agent(process.clock))),
            writes=writes,
            provider_roster=provider_roster,
            aliases=provisioned.aliases,
            turns=turns,
            birth_service=birth_service,
            loop=asyncio.get_running_loop(),
            issuer_url=config.external_mcp_issuer_url,
            allow_fake_ip_webhooks=config.external_mcp_allow_fake_ip_webhooks,
            delivery=delivery,
            host_deliver=_peer_host_deliver(peer),
            agent_calls=None if peer is None else peer.agent_calls,
            peer_status=live_status.peer,
            managed_births=births,
            configured_agents=config.agents,
            available_harnesses=_available_harnesses(config),
            memory_root=_resolve_memory_root(home, process.user_home),
            memory_search_uri=config.memory_search_uri,
        )
        await asyncio.to_thread(mcp_bridge.seed_sync_state)
        if sdk is not None:
            sdk.register_external_bridge(mcp_bridge)
        local_routes = LocalRoutes(
            writes,
            turns,
            provider_roster,
            operator,
            config.history_receipts(),
            process.euid,
            config.history_reference_receipts(),
            config.blocked_history_receipts(),
            harness.background,
            aliases=provisioned.aliases,
            managed_births=births,
            lookup_number=None if birth_service is None else birth_service.lookup,
            sender_lookup=timeline_sender_lookup(
                config.agents,
                births,
                provisioned.aliases,
                birth_service,
                external_lookup=mcp_bridge.lookup_external_sender,
            ),
            watch=watch,
            workspaces={entry.agent: entry.workspace for entry in config.agents},
            linked_files=process.linked_files,
            questions=OwnerQuestions(writes, process.clock.now),
            steps=OwnerSteps(writes, process.clock.now),
            models=harness.models,
            prove_reconciliation=harness.prove_reconciliation,
            usage_activity=lambda agent, hours, authorize: usage_ledger.query_activity(
                agent, hours=hours, authorize=authorize
            ),
            external_bridge=mcp_bridge,
        )
        operator_activity = OperatorActivity(
            writes,
            provider_roster,
            provisioned.aliases,
            harness.schedule_work,
            harness.models,
            worker_identities,
            shells.active_count,
        )
        operator_workers, operator_relay = configure_operator_peers(
            config,
            writes,
            provisioned.trust,
            local_routes.apply_operator,
            operator_activity,
            transport=None if peer is None else (peer.exchange, peer.sign),
            nonce=process.read_nonce,
            now=process.clock.now,
        )

        async def read_usage(raw: bytes) -> tuple[int, bytes, str]:
            return await activity.read(raw, turns.running_count)

        extra_routes = {
            **local_operator_routes(local_routes, delivery, operator_relay),
            ("POST", OWNER_ACTIVITY_PATH): read_usage,
            ("POST", RUNTIME_PATH): runtime_route(
                harness, provider_roster, worker_identities, provisioned.aliases, birth_service
            ),
            **live_status.routes(),
        }
        server = await start_health_server(
            "agent_host",
            config.port,
            home=home,
            image=process.image,
            auth_digests=frozenset({process.local_token_digest}),
            extra_routes=extra_routes,
        )
        _ = listeners.push_async_callback(stop_health_server, server)
        browser_cfg = (
            None
            if process.browser is None
            else replace(
                process.browser, extra_routers=(*process.browser.extra_routers, mcp_router)
            )
        )
        await maybe_start_browser_server(
            tasks, listeners, browser_cfg, extra_routes, clock=process.clock
        )
        _log.info("Agent Host ready on 127.0.0.1:%s", config.port)
        for agent in active:
            workers.start(agent)
        _ = tasks.create_task(sweep_queues(inbox, outbox, stop))
        _ = tasks.create_task(shells.sweep_loop(stop))
        _ = tasks.create_task(harness.monitor(stop, poll_s=config.poll_s))
        _ = tasks.create_task(live_status.sync_loop(stop))
        _ = tasks.create_task(mcp_bridge.hub.run_webhook_worker(stop))
        _ = tasks.create_task(mcp_bridge.run_schedule_loop(stop, poll_s=config.poll_s))
        start_schedule_tasks(
            tasks,
            writes,
            config,
            process.schedules,
            process.clock.now,
            {agent: entry.workspace for agent, entry in harness.settings.items()},
            stop,
            delivery=delivery,
            sdk=sdk,
            machine_peer=None if peer is None else peer.machine,
        )
        _start_peer_tasks(
            tasks, peer, home, process, stop, operator_relay, operator_workers, mcp_bridge
        )
        _ = await stop.wait()
        await listeners.aclose()
        inbox.stop()
        outbox.stop()


def _start_peer_tasks(
    tasks: asyncio.TaskGroup,
    peer: PeerWorker | None,
    home: Path,
    process: OwnerProcess,
    stop: asyncio.Event,
    operator: OperatorRelay | None,
    workers: OperatorWorkersPeer | None,
    mcp_bridge: HostExternalMcpBridge,
) -> None:
    if peer is None:
        return
    poll_s = process.config.poll_s
    _ = tasks.create_task(
        serve_peer_worker(
            peer,
            home,
            process.image,
            stop,
            poll_s=poll_s,
            operator=operator,
            workers=workers,
            clock=process.clock.now,
            extra_routes=(mcp_bridge.sync_route(),),
        )
    )
    _ = tasks.create_task(mcp_bridge.run_host_sync(peer, stop))
    if peer.machine is not None and process.config.machine_schedules is not None:
        _ = tasks.create_task(peer.machine.reconcile_until_stop(peer.exchange, stop, poll_s=poll_s))


async def _start_birth_service(
    managed: ManagedBirthState | None,
    sdk: OwnerSDKServer | None,
    provisioned: ProvisionedNode,
    workers: _BirthWorkers,
) -> ManagedBirthService | None:
    if managed is None:
        return None
    if sdk is None:
        raise ValueError("Managed child creation requires the local Owner SDK")
    clock = workers.process.clock
    service = await asyncio.to_thread(
        ManagedBirthService,
        managed,
        workers.writes,
        provisioned.trust,
        provisioned.aliases,
        clock.now,
        partial(fresh_agent, clock),
        workers.register,
        workers.stop,
        active=workers.active,
    )
    sdk.register_managed_births(service)
    for remote_agent in await asyncio.to_thread(service.remote_agents):
        workers.known.add(OriginPrincipal(f"agent:{remote_agent}"))
    return service


async def _start_sdk(
    serving: AsyncExitStack,
    process: OwnerProcess,
    writes: OwnerLocalWrites,
    peer: PeerWorker | None,
    home: Path,
    aliases: LegacyAgentAliases | None,
    delivery: AgentMessageDelivery | None,
    watch: LiveChatWatch | None,
    shells: OwnerShells,
    steps: OwnerSteps,
) -> OwnerSDKServer | None:
    targets = process.config.approved_schedule_targets()
    if not (process.config.enable_sdk or targets):
        return None
    if targets and (
        aliases is None or any(aliases.by_alias.get(item.alias) != item.agent for item in targets)
    ):
        raise ValueError("schedule message target differs from the verified legacy alias")
    machine = None if peer is None else peer.machine
    require_machine_routes(process.config, machine)
    sender = (
        None
        if peer is None or machine is None
        else partial(
            send_machine_schedule,
            machine,
            peer.exchange,
            asyncio.get_running_loop(),
            timeout_s=_PEER_TIMEOUT_S,
        )
    )
    authority = OwnerSDKServer(
        owner_sdk_socket_path(home, serving),
        process.schedules.interpreter,
        process.pid,
        writes,
        delivery,
        aliases,
        sender,
        None,
        OwnerQuestions(writes, process.clock.now),
        None
        if watch is None
        else lambda agent, generation: watch.publish(agent, generation, TimelineHead()),
        shells=shells,
        steps=steps,
    )
    return await serving.enter_async_context(serve_owner_sdk(authority, euid=process.euid))


def _register_agent_calls(
    process: OwnerProcess,
    writes: OwnerLocalWrites,
    turns: OwnerTurnExecutor,
    delivery: AgentMessageDelivery | None,
    sdk: OwnerSDKServer | None,
    peer: PeerWorker | None,
    *,
    birth_service: ManagedBirthService | None = None,
    known: set[OriginPrincipal] | None = None,
) -> PeerWorker | None:
    if sdk is None or not process.config.enable_sdk or process.read_nonce is None:
        return peer

    def on_remote_child(agent: UUID, alias: int) -> None:
        if birth_service is not None:
            birth_service.record_remote_alias(agent, alias)
        if known is not None:
            known.add(OriginPrincipal(f"agent:{agent}"))

    agent_calls = AgentPeerCalls(
        writes,
        turns,
        process.read_nonce,
        delivery,
        None if peer is None else peer.exchange,
        remote_birth=None if birth_service is None else birth_service.create_remote_child,
        on_remote_child=on_remote_child,
    )
    sdk.register_peer_calls(agent_calls)
    return None if peer is None else replace(peer, agent_calls=agent_calls)
