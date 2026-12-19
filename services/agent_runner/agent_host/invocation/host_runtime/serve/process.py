import asyncio
import logging
from contextlib import AsyncExitStack
from dataclasses import replace
from functools import partial
from pathlib import Path
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.agents.inbox.host_write import NotCurrentHostError, OriginPrincipal
from base.agents.incarnation.host_sdk import RESTART_REQUEST_LIMIT
from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import RuntimeDraft, TimelineHead
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.daemon.health import start_health_server, stop_health_server
from base.paths import repo_root
from services.agent_runner.agent_host.lifecycle.instance import HeldInstanceLock
from services.agent_runner.browser_http.server import (
    maybe_start_browser_server,
)

from ...agent_message_delivery import AgentMessageDelivery, ExternalInboxRoute
from ...external.harness_skills import HarnessSkills
from ...external.host_residents import CliTurnObserver
from ...host_local import HostLocalBoot, HostLocalWrites
from ...host_schedules import HostScheduleEngine
from ...host_turn import HostTurnExecutor
from ...host_turn_types import HostTurnInput, HostTurnNotSubmittedError, HostTurnResult
from ...provider.host_turn import HostHarnessConfig
from ...provider.usage_record import HostUsageRow
from ..birth import ManagedBirthService, ManagedBirthState, fresh_agent, prepare_managed_birth
from ..capabilities.memory import semantic_memory
from ..capabilities.schedule_engine import (
    HostScheduleDatabases,
    HostScheduleSink,
    build_schedule_service,
    reconcile_builtins_at_start,
    release_builtins,
    run_schedule_engine,
    script_launch,
    strip_retired_config,
)
from ..config import AgentConfig
from ..interactions.activity import (
    HOST_ACTIVITY_PATH,
    HOST_ATTENTION_FOCUS_PATH,
    HostUsageServices,
    prepare_host_balances,
    prepare_usage_services,
    run_initial_usage_sync,
)
from ..interactions.external_mcp_bridge import HostExternalMcpBridge, build_external_mcp_router
from ..interactions.host_shells import HostShells
from ..interactions.mcp_ops.external_mcp_ops import HostDeliverFn
from ..interactions.operator_contracts import RUNTIME_CONFIGURE_PATH
from ..interactions.operator_routing.label_route import OperatorLabels
from ..interactions.questions import HostQuestions
from ..interactions.runtime_overrides import (
    RuntimeHarnesses,
    RuntimeStore,
    compose_handoff,
    open_runtime_harnesses,
    runtime_route,
)
from ..interactions.steps import HostSteps
from ..interactions.timeline_turn import timeline_sender_lookup
from ..peer.agent_calls import AgentPeerCalls
from ..peer.agent_label import birth_displays
from ..peer.host_status import host_status
from ..peer.listener import PeerRoute
from ..peer.live_chat import LiveChatWatch
from ..peer.operator_activity import OperatorActivity
from ..peer.operator_relay import OperatorRelay, configure_operator_peers
from ..peer.operator_roster import OperatorWorkersPeer
from ..peer.peer_worker import PeerWorker, serve_peer_worker, start_peer_worker
from ..peer.queue_workers import QueueWake, sweep_queues
from ..provider_settings import (
    InputSettings,
    default_provider_home,
    harness_config,
    initial_known_principals,
)
from ..provision import ProvisionedNode, provision, vault_memory_root
from ..quiesce import HOST_QUIESCE_PATH, QuiesceGate, quiesce_route
from ..registry.host_registry import HostRegistry
from ..routes import HostCommands, LocalRoutes, local_operator_routes, operator_worker_identities
from ..sdk.host_sdk import HostSDKServer
from ..sdk.host_sdk_socket import host_sdk_socket_path, serve_host_sdk
from .birth_workers import BirthWorkers, start_birth_service
from .host_process import HostProcess, MeivaHarnessTurn
from .quota import bind_quota_fallback
from .standing_context import standing_context

_log = logging.getLogger(__name__)
_SQLITE_TIMEOUT_S = 5.0
_PEER_TIMEOUT_S = 5.0
_PEERS = ("agent:", "external:", "machine-schedule:")


async def _warm_rosters(routes: LocalRoutes, relay: OperatorRelay) -> None:
    """Read every local roster row once in the background, so the first roster after a start
    answers from the cache instead of opening thousands of agent databases in the request."""
    try:
        _ = await routes.read_roster()
        await relay.warm()
    except (NotCurrentHostError, OSError, SQLiteError, ValueError) as error:
        _log.warning("Roster warm-up stopped: %s", type(error).__name__)


def _host_turns(
    writes: HostLocalWrites,
    process: HostProcess,
    home: Path,
    active: set[UUID],
    harness: RuntimeHarnesses,
    sdk: HostSDKServer | None,
    watch: LiveChatWatch | None,
    usage: HostUsageServices,
) -> tuple[HostTurnExecutor, dict[UUID, Harness], QuiesceGate]:
    native = {agent: graph for agent, graph in process.native.items() if agent in active}
    configured_native = {
        agent for agent in active if harness.active_harness(agent) == Harness.MEIVA
    }
    if not active <= harness.settings.keys() | configured_native:
        raise RuntimeError("An active agent is missing its configured runtime")

    def native_graph(agent: UUID) -> MeivaHarnessTurn | None:
        if harness.active_harness(agent) != Harness.MEIVA:
            return None
        fallback = process.native_fallbacks
        return (None if fallback is None else fallback.graphs.get(agent)) or native.get(agent)

    async def execute(request: HostTurnInput) -> HostTurnResult:
        agent = request.inbound.receipt.agent
        request = replace(
            request,
            sender_lookup=harness.sender_lookup,
            opening_notes=compose_handoff(request),
            hosted_context=None
            if harness.standing_context is None
            else harness.standing_context(agent),
        )
        graph = native_graph(request.inbound.receipt.agent)
        if graph is None:
            if harness.active_harness(request.inbound.receipt.agent) == Harness.MEIVA:
                raise HostTurnNotSubmittedError("The configured Meiva fallback is unavailable")
            if watch is None:
                return await harness.run_turn(request)
            receipt = request.inbound.receipt
            publish = watch.publish

            def draft(block: int, index: int, text: str) -> None:
                publish(
                    receipt.agent,
                    RuntimeDraft(
                        inbox_id=str(receipt.inbox_id), block=block, index=index, text=text
                    ),
                )

            return await harness.run_turn(
                request,
                draft=draft,
                on_work_step=lambda: timeline_changed(receipt.agent),
            )
        return await graph.execute(
            turns,
            request,
            home=home,
            clock=process.clock,
            sdk=sdk if process.config.enable_sdk else None,
        )

    async def read_reply(agent: UUID, result: HostTurnResult) -> str:
        if result.harness == Harness.MEIVA.value:
            from services.agent_runner.agent_host.invocation.host_native import (
                read_native_host_reply,
            )

            return await asyncio.to_thread(read_native_host_reply, writes, agent, result)
        return await harness.read_reply(agent, result)

    loop = asyncio.get_running_loop()

    def timeline_changed(agent: UUID) -> None:
        if watch is not None:
            _ = loop.call_soon_threadsafe(watch.publish, agent, TimelineHead())

    quiesce = QuiesceGate(process.clock.now)
    turns = HostTurnExecutor(
        writes,
        execute,
        process.clock.now,
        resolve_reply=read_reply,
        resolve_work_steps=harness.read_work_steps,
        resolve_input_timestamp=harness.read_input_timestamp,
        cooperative_cancel=lambda agent: native_graph(agent) is not None,
        interrupt=harness.interrupt,
        stopped_work=harness.stopped_work,
        consumed_inputs=harness.consumed_inputs,
        active_handoff=harness.active_handoff,
        quota_retry=harness.quota_retry,
        admit_steering=harness.quota_steering_allowed,
        isolate_writer=harness.isolate_writer,
        isolate_startup_writer=harness.isolate_startup_writer,
        prove_completion=harness.prove_startup_completion,
        on_timeline_head=timeline_changed,
        observe_activity=usage.observe_turn,
        block_new_claims=quiesce.is_quiescing,
        on_turn_finished=quiesce.notify_turn_finished,
    )
    harness.turns = turns
    provider_roster = {
        agent: harness.active_harness(agent) or entry.harness
        for agent, entry in harness.settings.items()
    }
    for agent in active - provider_roster.keys():
        provider_roster[agent] = Harness.MEIVA
    return turns, provider_roster, quiesce


def _cli_turn_observer(usage: HostUsageServices, watch: LiveChatWatch | None) -> CliTurnObserver:
    """Move the live timeline head and the hourly usage roll-up; runs off the event loop.

    The turn and its usage rows were written together (`record_cli_turn`); this only follows them.
    """
    loop = asyncio.get_running_loop()

    def observe(agent: UUID, after: int, rows: tuple[HostUsageRow, ...]) -> None:
        _ = after
        if rows:
            usage.usage_sync.on_rows_indexed(agent, rows)
        if watch is not None:
            _ = loop.call_soon_threadsafe(watch.publish, agent, TimelineHead())

    return observe


def _prepare_native_fallback(process: HostProcess, runtime: RuntimeStore, agent: UUID) -> None:
    fallback = process.native_fallbacks
    try:
        ready = fallback is not None and fallback.prepare(
            runtime.effective(agent, runtime.pin(agent))
        )
    except (OSError, ValueError):
        ready = False
    if not ready:
        _log.warning("Configured Meiva fallback is unavailable for agent %s", agent)


async def serve_host(instance: HeldInstanceLock, process: HostProcess, stop: asyncio.Event) -> None:
    """Serve until `stop`."""
    home = instance.home
    managed = await asyncio.to_thread(
        prepare_managed_birth,
        process.config,
        registry=HostRegistry(home, darwin=process.darwin, now=process.clock.now),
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

    def admit(principal: OriginPrincipal, agent: UUID) -> bool:
        # Any Agent, external identity or machine schedule of a cluster member may reach an
        # Agent hosted here; the peer route has already checked the cluster token and membership.
        return agent in active and (principal in known or principal.value.startswith(_PEERS))

    boot = HostLocalBoot(
        MembershipLog(config.cluster, bytes.fromhex(config.operator_key), config.genesis_digest),
        _SQLITE_TIMEOUT_S,
        admit,
        inbox,
        lambda _: {},
    )
    writes = boot.open_writer(instance, local_node=config.node, darwin=process.darwin)
    await asyncio.to_thread(
        strip_retired_config,
        HostRegistry(home, darwin=process.darwin, now=process.clock.now),
        process.config_path,
    )
    runtime = RuntimeStore(writes, config)
    resume_config = await asyncio.to_thread(runtime.load)
    balances = await asyncio.to_thread(
        prepare_host_balances,
        home,
        config.node,
        process.euid,
        process.clock.now(),
        darwin=process.darwin,
    )
    skills = await asyncio.to_thread(HarnessSkills.load, repo_root())
    await asyncio.to_thread(
        skills.prepare_all,
        partial(default_provider_home, user_home=process.user_home),
    )
    make_settings = partial(
        harness_config,
        config,
        home,
        environ=process.environ,
        user_home=process.user_home,
        clock=process.clock.now,
        managed_claude_credentials=process.managed_claude_credentials,
        on_persist_balance=balances.persist_balance,
        prepare_home=skills.prepare,
        input_settings=await asyncio.to_thread(
            InputSettings.load, home, {**process.input_environ, **process.environ}
        ),
    )
    harness_configs: dict[UUID, HostHarnessConfig] = {}

    def prepare_agent(entry: AgentConfig) -> None:
        pin = runtime.pin(entry.agent)
        effective = runtime.effective(entry.agent, pin)
        if effective.native is None:
            harness_configs[entry.agent] = make_settings(effective)
        elif pin is not None:
            _prepare_native_fallback(process, runtime, entry.agent)

    provisioned = await asyncio.to_thread(
        provision,
        writes,
        resume_config,
        home=home,
        user_home=process.user_home,
        euid=process.euid,
        prepare_agent=prepare_agent,
    )
    active.update(provisioned.local_agents)
    async with AsyncExitStack() as serving:
        external = ExternalInboxRoute()
        peer = await start_peer_worker(
            serving,
            config.peer,
            provisioned.trust,
            writes,
            home,
            owner_uid=process.euid,
            wake_outbox=outbox.wake,
            external=external,
            timeout_s=_PEER_TIMEOUT_S,
            nonce=process.read_nonce,
            clock=process.clock.now,
        )
        delivery = (
            peer.delivery
            if peer is not None
            else None
            if managed is None
            else AgentMessageDelivery(writes, outbox.wake, external=external)
        )
        nonce = process.read_nonce
        watch = LiveChatWatch(active, nonce()[:32]) if nonce is not None else None
        shells = HostShells(writes, home, process.clock.now, token_factory=process.read_nonce)
        steps = HostSteps(writes, process.clock.now)
        sdk = await _start_sdk(
            serving,
            process,
            writes,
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
            make_settings,
            process.clock,
            sdk.tools if config.enable_sdk else None,
            serving,
        )
        if process.native_fallbacks is not None:
            harness.prepare_native = process.native_fallbacks.prepare
        usage = await asyncio.to_thread(
            prepare_usage_services,
            balances,
            config,
            home,
            writes,
            harness,
            provisioned.aliases,
            process.clock.now,
            darwin=process.darwin,
            user_home=process.user_home,
            list_agents=lambda: tuple(active),
            mint_span_id=lambda: str(fresh_agent(process.clock)),
            system_timezone=process.system_timezone,
        )
        turns, provider_roster, quiesce = _host_turns(
            writes, process, home, active, harness, sdk, watch, usage
        )
        harness.cli_turn_observers.append(_cli_turn_observer(usage, watch))
        for agent in active:
            _ = await asyncio.to_thread(turns.recover_startup, agent)
        await _run_live_services(
            home,
            process,
            managed,
            provisioned,
            writes,
            stop,
            active,
            inbox,
            outbox,
            operator,
            delivery,
            sdk,
            peer,
            harness,
            turns,
            provider_roster,
            quiesce,
            watch,
            shells,
            usage,
        )


def _bind_external_services(
    delivery: AgentMessageDelivery | None,
    sdk: HostSDKServer,
    harness: RuntimeHarnesses,
    bridge: HostExternalMcpBridge,
    shared_memory: Path,
) -> None:
    """Outboxes hand messages for external agents to the bridge, built after delivery."""
    if delivery is not None and delivery.external is not None:
        delivery.external.deliver = bridge.deliver_to_external
    sdk.register_external_bridge(bridge)
    harness.standing_context = standing_context(harness.store.entries, bridge, shared_memory)


def _peer_host_deliver(peer: PeerWorker | None) -> HostDeliverFn | None:
    if peer is None or peer.host_deliver is None:
        return None
    return peer.host_deliver.deliver


async def _run_live_services(
    home: Path,
    process: HostProcess,
    managed: ManagedBirthState | None,
    provisioned: ProvisionedNode,
    writes: HostLocalWrites,
    stop: asyncio.Event,
    active: set[UUID],
    inbox: QueueWake,
    outbox: QueueWake,
    operator: OriginPrincipal,
    delivery: AgentMessageDelivery | None,
    sdk: HostSDKServer,
    peer: PeerWorker | None,
    harness: RuntimeHarnesses,
    turns: HostTurnExecutor,
    provider_roster: dict[UUID, Harness],
    quiesce: QuiesceGate,
    watch: LiveChatWatch | None,
    shells: HostShells,
    usage: HostUsageServices,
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
        workers = BirthWorkers(
            tasks,
            process,
            home,
            writes,
            stop,
            active,
            inbox,
            outbox,
            delivery,
            peer,
            harness,
            turns,
            provider_roster,
            usage.births,
            worker_identities,
        )
        birth_service = await start_birth_service(managed, sdk, provisioned, workers)
        peer = _register_agent_calls(
            process, writes, turns, delivery, sdk, peer, birth_service=birth_service
        )
        live_status = host_status(
            config,
            home,
            process.euid,
            writes.read_membership_snapshot,
            process.clock.now,
            None if peer is None else peer.status,
            user_home=process.user_home,
            environ=process.environ,
            on_persist_balance=usage.balances.persist_balance,
            local_host_balances=usage.balances.local_host_balances,
            cluster_balances=usage.balances.cluster_balances,
        )
        harness.quota = await bind_quota_fallback(
            process,
            home,
            harness,
            turns,
            inbox,
            provider_roster,
            worker_identities,
            live_status,
            sdk,
        )
        if peer is not None:
            peer = replace(peer, status=live_status.peer)
        builtins = await asyncio.to_thread(release_builtins, process.schedules)
        await asyncio.to_thread(
            reconcile_builtins_at_start,
            writes,
            builtins,
            timezone=process.system_timezone if isinstance(process.system_timezone, str) else None,
            now=process.clock.now(),
        )
        engine = HostScheduleEngine(
            HostScheduleDatabases(writes, lambda: tuple(active)),
            HostScheduleSink(writes, delivery),
            script_launch(process.schedules, sdk_socket=sdk.path, home=home, builtins=builtins),
            process.clock.now,
            register_process=sdk.register_schedule_process,
        )
        sdk.bind_schedules(engine)
        b = process.browser
        mcp_bridge, mcp_router = build_external_mcp_router(
            state_dir=home / "state",
            local_node=config.node,
            darwin=process.darwin,
            gateway_token_digest=b.token_digest if b else process.local_token_digest,
            clock=process.clock.now,
            allocate_uuid=partial(fresh_agent, process.clock),
            mint_secret=process.read_nonce or (lambda: str(fresh_agent(process.clock))),
            writes=writes,
            provider_roster=provider_roster,
            aliases=provisioned.aliases,
            turns=turns,
            schedule_engine=engine,
            default_timezone=(
                process.system_timezone if isinstance(process.system_timezone, str) else None
            ),
            birth_service=birth_service,
            loop=asyncio.get_running_loop(),
            issuer_url=config.external_mcp_issuer_url,
            allow_fake_ip_webhooks=config.external_mcp_allow_fake_ip_webhooks,
            host_deliver=_peer_host_deliver(peer),
            agent_calls=None if peer is None else peer.agent_calls,
            peer_status=live_status.peer,
            managed_births=usage.births,
            configured_agents=config.agents,
            available_harnesses=config.available_harnesses(),
            memory_root=vault_memory_root(home, process.user_home),
            memory_search_uri=config.memory_search_uri,
            memory_semantic=semantic_memory(process.environ, config.memory_search_uri),
        )
        await asyncio.to_thread(mcp_bridge.seed_sync_state)
        _bind_external_services(
            delivery, sdk, harness, mcp_bridge, vault_memory_root(home, process.user_home)
        )
        sender_lookup = harness.sender_lookup = timeline_sender_lookup(
            mcp_bridge.labels,
            usage.births,
            provisioned.aliases,
            birth_service,
            external_lookup=mcp_bridge.lookup_external_sender,
        )
        displays = birth_displays(config.agents, usage.births)
        local_routes = LocalRoutes(
            writes,
            turns,
            provider_roster,
            operator,
            config.history_receipts(),
            process.euid,
            config.history_reference_receipts(),
            config.blocked_history_receipts(),
            aliases=provisioned.aliases,
            managed_births=usage.births,
            lookup_number=mcp_bridge.resolve_alias,
            sender_lookup=sender_lookup,
            watch=watch,
            workspaces={entry.agent: entry.workspace for entry in config.agents},
            linked_files=process.linked_files,
            questions=HostQuestions(writes, process.clock.now),
            steps=HostSteps(writes, process.clock.now),
            models=harness.models,
            prove_reconciliation=harness.prove_reconciliation,
            interrupt_reconciliation=harness.reconcile_agy_turn,
            usage_activity=usage.query_activity,
            external_bridge=mcp_bridge,
            on_user_send=usage.observe_user_send,
            commands=HostCommands(home=home, environ=process.environ),
            labels=OperatorLabels(
                mcp_bridge.labels.birth, lambda agent: mcp_bridge.seed_sync_state((agent,))
            ),
            birth_displays=displays,
            runtime=runtime_route(harness, provider_roster, worker_identities),
        )
        sdk.timeline.reader = local_routes.read_self_timeline
        operator_activity = OperatorActivity(
            writes,
            provider_roster,
            provisioned.aliases,
            harness.schedule_work,
            harness.models,
            worker_identities,
            shells.active_count,
            shells.active_rows,
            birth_labels=mcp_bridge.labels.birth,
            birth_displays=displays,
        )
        op_workers, op_relay = await configure_operator_peers(
            config,
            writes,
            lambda: tuple(active),
            local_routes.apply_operator,
            operator_activity,
            exchange=None if peer is None else peer.exchange,
            directory=None if peer is None else peer.directory,
            now=process.clock.now,
            external_rows=partial(mcp_bridge.list_node_roster, live=True),
            agent_rows=local_routes.read_agent_rows,
        )

        async def read_usage(raw: bytes) -> tuple[int, bytes, str]:
            return await usage.activity.read(raw, turns.running_count)

        sched_http, sched_peer = build_schedule_service(
            writes,
            config.node,
            engine,
            home,
            process.clock.now,
            peer,
            agents=lambda: tuple(provider_roster),
            agent_alias=lambda agent: sender_lookup(agent)[1],
            delivery=delivery,
        )

        extra_routes = {
            **local_operator_routes(local_routes, delivery, op_relay),
            ("POST", HOST_ACTIVITY_PATH): read_usage,
            ("POST", HOST_ATTENTION_FOCUS_PATH): usage.activity.record_focus,
            **live_status.routes(),
            **sched_http,
            ("POST", HOST_QUIESCE_PATH): quiesce_route(quiesce, lambda: turns.running_count),
        }
        server = await start_health_server(
            "agent_host",
            config.port,
            home=home,
            image=process.image,
            auth_digests=frozenset({process.local_token_digest}),
            extra_routes=extra_routes,
            body_limits={("POST", RUNTIME_CONFIGURE_PATH): RESTART_REQUEST_LIMIT},
        )
        _ = listeners.push_async_callback(stop_health_server, server)
        browser = process.browser
        browser_cfg = browser and replace(
            browser, extra_routers=(*browser.extra_routers, mcp_router), updating=quiesce.updating
        )
        await maybe_start_browser_server(
            tasks, listeners, browser_cfg, extra_routes, clock=process.clock
        )
        _log.info("Agent Host ready on 127.0.0.1:%s", config.port)
        for agent in active:
            workers.start_managed(agent)
            workers.start_sender(agent)
        workers.start_node_outbox()
        _ = tasks.create_task(sweep_queues(inbox, outbox, stop))
        _ = tasks.create_task(_warm_rosters(local_routes, op_relay))
        _ = tasks.create_task(shells.sweep_loop(stop))
        _ = tasks.create_task(harness.monitor(stop, poll_s=config.poll_s))
        _ = tasks.create_task(live_status.sync_loop(stop))
        _ = tasks.create_task(
            run_initial_usage_sync(usage.usage_sync, usage.usage_ledger.backfill_agent)
        )
        _ = tasks.create_task(mcp_bridge.hub.run_webhook_worker(stop))
        _ = tasks.create_task(run_schedule_engine(engine, stop))
        _start_peer_tasks(
            tasks, peer, home, process, stop, op_relay, op_workers, mcp_bridge, sched_peer
        )
        _ = await stop.wait()
        quiesce.shutdown(turns.cancel_for_shutdown)
        await listeners.aclose()
        inbox.stop()
        outbox.stop()


def _start_peer_tasks(
    tasks: asyncio.TaskGroup,
    peer: PeerWorker | None,
    home: Path,
    process: HostProcess,
    stop: asyncio.Event,
    operator: OperatorRelay | None,
    workers: OperatorWorkersPeer | None,
    mcp_bridge: HostExternalMcpBridge,
    schedule_peer_routes: tuple[PeerRoute, ...],
) -> None:
    if peer is None:
        return
    poll_s = process.config.poll_s
    ctx = process.config, process.config_path, process.user_home, process.euid, process.darwin
    peer_extra_routes = (mcp_bridge.sync_route(), *schedule_peer_routes)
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
            extra_routes=peer_extra_routes,
            deploy_context=ctx,
        )
    )
    _ = tasks.create_task(mcp_bridge.run_host_sync(peer, stop))


async def _start_sdk(
    serving: AsyncExitStack,
    process: HostProcess,
    writes: HostLocalWrites,
    home: Path,
    aliases: LegacyAgentAliases | None,
    delivery: AgentMessageDelivery | None,
    watch: LiveChatWatch | None,
    shells: HostShells,
    steps: HostSteps,
) -> HostSDKServer:
    authority = HostSDKServer(
        host_sdk_socket_path(home, serving),
        process.schedules.interpreter,
        process.pid,
        writes,
        delivery,
        aliases,
        None,
        HostQuestions(writes, process.clock.now),
        None if watch is None else lambda agent: watch.publish(agent, TimelineHead()),
        shells=shells,
        steps=steps,
        node_send=HostScheduleSink(writes, delivery).from_node,
    )
    return await serving.enter_async_context(serve_host_sdk(authority, euid=process.euid))


def _register_agent_calls(
    process: HostProcess,
    writes: HostLocalWrites,
    turns: HostTurnExecutor,
    delivery: AgentMessageDelivery | None,
    sdk: HostSDKServer | None,
    peer: PeerWorker | None,
    *,
    birth_service: ManagedBirthService | None = None,
) -> PeerWorker | None:
    if sdk is None or not process.config.enable_sdk or process.read_nonce is None:
        return peer

    def on_remote_child(agent: UUID, alias: int) -> None:
        if birth_service is not None:
            birth_service.record_remote_alias(agent, alias)

    agent_calls = AgentPeerCalls(
        writes,
        turns,
        process.read_nonce,
        delivery,
        None if peer is None else peer.exchange,
        remote_birth=None if birth_service is None else birth_service.create_remote_child,
        external_birth=None if birth_service is None else birth_service.create_external_child,
        on_remote_child=on_remote_child,
    )
    sdk.register_peer_calls(agent_calls)
    return None if peer is None else replace(peer, agent_calls=agent_calls)
