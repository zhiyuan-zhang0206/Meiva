import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import LiveHostModel
from base.api_contracts.host.host_capability_wire import RESTART_REQUEST_LIMIT
from base.daemon.health import RouteHandler, start_health_server, stop_health_server
from base.lm.harness.session import BackgroundItem
from base.paths import memory_dir
from meiva_meta_harness.agent_host.daemon.schedules.builtin_schedules import BuiltinSchedule
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.birth import (
    ManagedBirthService,
    ManagedBirthState,
    fresh_agent,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.lifecycle_capability import (
    LifecycleAccess,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.memory import (
    semantic_memory,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.schedule_engine import (
    HostScheduleDatabases,
    HostScheduleSink,
    build_schedule_service,
    reconcile_builtins_at_start,
    release_builtins,
    run_schedule_engine,
    script_launch,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.script_schedules import (
    CREATE_SCRIPT_ROUTE,
    script_creator,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.capability import (
    UserAccess,
    UserLabels,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    RUNTIME_CONFIGURE_PATH,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import HostConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    FleetAliasStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.mcp_subscriptions import (
    read_last_contact,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.subscription_balances import (
    LocalSubscriptionBalances,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import (
    AgentLivenessLink,
    HostLocalAPI,
    build_local_api,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.activity import (
    HostUsageServices,
    prepare_usage_services,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.activity_contracts import (
    ActivityRequest,
    ActivitySnapshot,
    read_local_activity,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
    build_external_mcp_router,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.file_routes import (
    LocalFileStreams,
    LocalFileWatch,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.host_shells import (
    HostShells,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.questions import (
    HostQuestions,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeHarnesses,
    open_runtime_harnesses,
    runtime_route,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.steps import HostSteps
from meiva_meta_harness.agent_host.invocation.host_runtime.notifications.snapshot import (
    HostNotifications,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provision import ProvisionedHost
from meiva_meta_harness.agent_host.invocation.host_runtime.quiesce import QuiesceGate, quiesce_route
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.routes import (
    HostCommands,
    LocalRoutes,
    local_user_routes,
    user_worker_identities,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk_socket import (
    host_sdk_socket_path,
    serve_host_sdk,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.birth_workers import (
    BirthWorkers,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.create_agent import (
    HostCreateAgentService,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_build import host_delivery
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.harness_restart import (
    harness_catalogue,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_process import HostProcess
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_stop import serve_until
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.local_boot import (
    PreparedClients,
    prepare_host,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.queue_workers import (
    QueueWake,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.standing_context import (
    standing_context,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_calls import (
    ReadLiveness,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    birth_displays,
    birth_labels,
    timeline_sender_lookup,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.conversation import (
    LocalConversation,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.host_status import (
    BalanceOffer,
    HostStatusService,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.live_chat import (
    ConversationStreams,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
    WorkerIdentity,
    worker_identity,
)
from meiva_meta_harness.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    HostSchedulesService,
)
from meiva_meta_harness.agent_host.lifecycle.instance import HeldInstanceLock
from meiva_meta_harness.browser_http.external_mcp import EventHub
from meiva_meta_harness.browser_http.notification_wire import NotificationSnapshot
from meiva_meta_harness.browser_http.server import BrowserListenerConfig, maybe_start_browser_server
from meiva_meta_harness.deploy_tools.composition.roster_streams import (
    changes_publisher,
    compose_roster_streams,
    initial_workspaces,
)
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal
from meiva_meta_harness.fleet.activity import activity_peer_route, pull_activity
from meiva_meta_harness.fleet.agents.agent_calls import AgentPeerCalls
from meiva_meta_harness.fleet.aliases import FleetAliasSync
from meiva_meta_harness.fleet.config import PeerConfig
from meiva_meta_harness.fleet.host_status import HostStatusPeer
from meiva_meta_harness.fleet.listener import PeerRoute, StreamPeerRoute
from meiva_meta_harness.fleet.runtime import PeerWorker, serve_peer_worker, start_peer_worker
from meiva_meta_harness.fleet.schedules import bind_schedule_peers
from meiva_meta_harness.fleet.user.conversation import ConversationEndpoint
from meiva_meta_harness.fleet.user.file_stream import FileEndpoint
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.host.net.peer_exchange import HOST_QUIESCE_PATH

from .births import start_births
from .create_agent import compose_create_agent_service
from .moves import compose_moves

_log = logging.getLogger(__name__)
_PEER_TIMEOUT_S = 5.0


@dataclass(slots=True)
class _NotificationRelayLink:
    relay: UserRelay | None = None

    async def read(self) -> tuple[tuple[NotificationSnapshot, ...], tuple[str, ...]]:
        relay = self.relay
        return ((), ()) if relay is None else await relay.peer_notifications()


def _host_notifications(
    writes: HostLocalWrites,
    provider_roster: dict[UUID, Harness],
    displays: Callable[[UUID], bool],
    birth_labels: Callable[[UUID], str | None],
    alias_for: Callable[[UUID], int | None],
    projection: ProjectionReader,
    monotonic: Callable[[], float],
) -> tuple[HostNotifications, _NotificationRelayLink]:
    link = _NotificationRelayLink()
    notifications = HostNotifications(
        writes,
        lambda: tuple(provider_roster),
        displays,
        birth_labels,
        alias_for,
        projection,
        remote_snapshots=link.read,
        monotonic=monotonic,
    )
    return notifications, link


async def _reconcile_builtins(
    process: HostProcess, writes: HostLocalWrites
) -> tuple[BuiltinSchedule, ...]:
    builtins = await asyncio.to_thread(release_builtins, process.schedules)
    await asyncio.to_thread(
        reconcile_builtins_at_start,
        writes,
        builtins,
        timezone=process.timezone_name,
        now=process.clock.now(),
    )
    return builtins


def _combined_schedule_work(
    delivery_service: DeliveryService,
    clients: PreparedClients,
    now_epoch: Callable[[], float],
) -> Callable[[UUID], Awaitable[tuple[BackgroundItem, ...]]]:
    async def schedule_work(agent: UUID) -> tuple[BackgroundItem, ...]:
        managed = delivery_service.schedule_work(agent)
        if agent not in clients.signals.bridge_agents:
            return managed
        now = now_epoch()
        attached = await asyncio.to_thread(clients.status.background_work, agent)
        return (*managed, *(item for item in attached if item.pending_at(now)))

    return schedule_work


def _attached_displays(
    base_displays: Callable[[UUID], bool],
    clients: PreparedClients,
) -> Callable[[UUID], bool]:
    def displays(agent: UUID) -> bool:
        return base_displays(agent) and (
            agent not in clients.signals.bridge_agents
            or clients.identity.active_binding(agent) is not None
        )

    return displays


def _live_extra_routes(
    local_routes: LocalRoutes,
    delivery: AgentMessageDelivery,
    relay: UserRelay | None,
    local: HostLocalAPI,
    quiesce: QuiesceGate,
    delivery_service: DeliveryService,
) -> dict[tuple[str, str], RouteHandler]:
    return {
        **local_user_routes(local_routes, delivery, relay, local=local),
        ("POST", HOST_QUIESCE_PATH): quiesce_route(quiesce, lambda: delivery_service.running_count),
    }


def _wire_user_access(
    user_access: UserAccess,
    sched_service: HostSchedulesService,
    live_status: HostStatusService,
    usage: HostUsageServices,
    delivery_service: DeliveryService,
    peer: PeerWorker | None,
    create_agent_service: HostCreateAgentService,
) -> None:
    user_access.host_schedules = sched_service
    user_access.balances = live_status.read_balances
    user_access.create_agent_options = create_agent_service.list_options
    user_access.create_agent = create_agent_service.create
    user_access.usage = lambda request: usage.activity.read(
        request,
        lambda: delivery_service.running_count,
        None
        if peer is None
        else partial(pull_activity, peer.exchange, live_status.known_hosts - {live_status.node}),
    )


async def serve_host(
    instance: HeldInstanceLock,
    process: HostProcess,
    stop: asyncio.Event,
    *,
    peer_config: PeerConfig | None = None,
) -> None:
    """Bind the local Host and, when configured, its Fleet transport."""
    local = await prepare_host(
        instance, process, frozenset() if peer_config is None else frozenset(peer_config.endpoints)
    )
    home, process, writes = instance.home, local.process, local.writes
    config, provisioned = process.config, local.provisioned
    client_run = provisioned.bridge_agents | provisioned.cloud_agents
    async with AsyncExitStack() as serving:
        peer = await start_peer_worker(
            peer_config,
            writes,
            home,
            timeout_s=_PEER_TIMEOUT_S,
            clock=process.clock.now,
        )
        delivery = AgentMessageDelivery(writes) if peer is None else peer.delivery
        watch = ConversationStreams()
        shells = await asyncio.to_thread(
            partial(HostShells, writes, home, process.clock.now, token_factory=process.read_nonce)
        )
        lifecycle = LifecycleAccess(shells=shells)
        sdk = await _start_sdk(
            serving,
            process,
            writes,
            home,
            delivery,
        )
        harness = open_runtime_harnesses(
            local.runtime,
            local.harness_configs,
            local.make_settings,
            process.clock,
            sdk.tools if config.enable_sdk else None,
            process.rng,
        )
        harness.prepare_meiva_harness = process.meiva_harness.prepare
        usage = await asyncio.to_thread(
            prepare_usage_services,
            local.balance_db.host_db,
            config,
            home,
            writes,
            local.fleet.alias,
            process.clock.now,
            darwin=process.darwin,
            list_agents=lambda: tuple(local.active),
            mint_span_id=lambda: str(fresh_agent(process.clock)),
            system_timezone=process.system_timezone,
        )
        delivery_service, provider_roster, quiesce = host_delivery(
            writes,
            process,
            home,
            local.active - client_run,
            harness,
            sdk,
            watch,
            usage,
        )
        provider_roster.update(
            {entry.agent: entry.harness for entry in config.agents if entry.agent in client_run}
        )
        await _run_live_services(
            home,
            process,
            local.managed,
            provisioned,
            local.fleet,
            writes,
            stop,
            local.active,
            local.inbox,
            local.user,
            delivery,
            sdk,
            peer,
            harness,
            delivery_service,
            provider_roster,
            quiesce,
            watch,
            shells,
            lifecycle,
            usage,
            local.balances,
            local.clients,
        )


def _bind_external_services(
    sdk: HostSDKServer,
    harness: RuntimeHarnesses,
    bridge: HostExternalMcpBridge,
    shared_memory: Path,
) -> None:
    sdk.register_external_bridge(bridge)
    harness.standing_context = standing_context(bridge, shared_memory)


def agent_nester(
    registry: HostRegistry, writes: HostLocalWrites, workers: dict[UUID, WorkerIdentity]
) -> Callable[[UUID, UUID | None], None]:
    """The user's write of where one of this Host's Agents is nested."""

    def nest(agent: UUID, nested_under: UUID | None) -> None:
        # Under the commit gate, so a move that pauses the Agent sees the write or refuses it.
        with writes.node.commit_gate:
            writes.require_not_moving(agent)
            entry = registry.set_nested_under(agent, nested_under)
            identity = worker_identity(entry)
            if identity is None:
                _ = workers.pop(agent, None)
            elif (current := workers.get(agent)) is None:
                workers[agent] = identity
            else:  # the running model may differ from the recorded one
                workers[agent] = replace(current, nested_under=nested_under)

    return nest


def _bridge_model_persister(
    registry: HostRegistry,
    models: dict[UUID, LiveHostModel],
    workers: dict[UUID, WorkerIdentity],
) -> Callable[[UUID, str | None, str | None], bool]:
    def persist(agent: UUID, model: str | None, reasoning_effort: str | None) -> bool:
        if model is None and reasoning_effort is None:
            return False
        current = models.get(agent)
        persisted = False
        updated = registry.update_model(agent, model=model, reasoning_effort=reasoning_effort)
        if updated is not None:
            persisted, next_model, next_effort = updated
        else:
            next_model = (
                model if model is not None else (None if current is None else current.model)
            )
            next_effort = reasoning_effort
        mem_changed = False
        if next_model is not None and next_model.strip() and len(next_model) <= 256:
            live = LiveHostModel(model=next_model, reasoning_effort=next_effort)
            if current != live:
                models[agent] = live
                mem_changed = True
            if (worker := workers.get(agent)) is not None and worker.model != next_model:
                workers[agent] = replace(worker, model=next_model)
                mem_changed = True
        return persisted or mem_changed

    return persist


async def _schedule_engine(
    process: HostProcess,
    writes: HostLocalWrites,
    workers: BirthWorkers,
    delivery: AgentMessageDelivery,
    sdk: HostSDKServer,
) -> HostScheduleEngine:
    """The engine of this Host's schedules, told when an Agent leaves."""
    engine = HostScheduleEngine(
        HostScheduleDatabases(writes, lambda: tuple(workers.active)),
        HostScheduleSink(delivery, asyncio.get_running_loop()),
        script_launch(
            process.schedules,
            sdk_socket=sdk.path,
            agent_workspace=workers.workspaces.__getitem__,
            builtins=await _reconcile_builtins(process, writes),
        ),
        process.clock.now,
        timers=process.clock.timers,
        register_process=sdk.register_schedule_process,
    )
    workers.release_schedules = engine.release
    return engine


async def _run_live_services(
    home: Path,
    process: HostProcess,
    managed: ManagedBirthState | None,
    provisioned: ProvisionedHost,
    fleet: FleetAliasStore,
    writes: HostLocalWrites,
    stop: asyncio.Event,
    active: set[UUID],
    inbox: QueueWake,
    user: OriginPrincipal,
    delivery: AgentMessageDelivery,
    sdk: HostSDKServer,
    peer: PeerWorker | None,
    harness: RuntimeHarnesses,
    delivery_service: DeliveryService,
    provider_roster: dict[UUID, Harness],
    quiesce: QuiesceGate,
    watch: ConversationStreams,
    shells: HostShells,
    lifecycle: LifecycleAccess,
    usage: HostUsageServices,
    balances: LocalSubscriptionBalances,
    clients: PreparedClients,
) -> None:
    config = process.config
    entries = harness.store.entries
    worker_identities = user_worker_identities(config, provider_roster, writes.changes.mark)
    async with asyncio.TaskGroup() as tasks, AsyncExitStack() as listeners:
        workers = BirthWorkers(
            tasks,
            process,
            home,
            writes,
            stop,
            active,
            inbox,
            harness,
            delivery_service,
            provider_roster,
            worker_identities,
            initial_workspaces(writes.changes.mark, config.agents, provisioned),
            clients.signals.bridge_agents,
        )
        alias_sync, birth_service = await start_births(
            managed,
            sdk,
            fleet,
            peer,
            workers,
            lambda: str(fresh_agent(process.clock)),
            (catalogue := harness_catalogue(process)).check_model,
        )
        schedule_work = _combined_schedule_work(
            delivery_service, clients, lambda: process.clock.now().timestamp()
        )
        displays = _attached_displays(birth_displays(entries), clients)
        liveness_link = AgentLivenessLink()
        user_activity = UserActivity(
            writes,
            provider_roster,
            fleet.alias,
            schedule_work,
            harness.models,
            worker_identities,
            shells.active_counts,
            shells.active_rows,
            birth_labels=birth_labels(entries),
            birth_displays=displays,
            context_usage=harness.initial.context_usage_store.get,
            read_attached_in_conn=clients.status.read_in_conn,
            has_bridge_binding=lambda agent: clients.identity.active_binding(agent) is not None,
            running_turn_id=delivery_service.running_turn_id,
            has_workspace=lambda agent: agent in workers.workspaces,
            last_contact=partial(read_last_contact, writes.node.host_db),
        )
        peer, agent_calls = _register_agent_calls(
            process,
            writes,
            delivery_service,
            delivery,
            sdk,
            peer,
            projection=harness.projection,
            birth_service=birth_service,
            attached_status=clients.status,
            read_liveness=liveness_link,
        )
        live_status = _host_status(
            config,
            None if peer is None else peer.status,
            balances,
            writes.node.known_hosts,
        )
        create_agent_service, create_agent_peers = compose_create_agent_service(
            process,
            harness,
            delivery_service,
            inbox,
            provider_roster,
            worker_identities,
            lifecycle,
            writes.node.known_hosts,
            birth_service,
            peer,
            catalogue,
        )
        if peer is not None:
            peer = replace(peer, status=live_status.peer)
        engine = await _schedule_engine(process, writes, workers, delivery, sdk)
        mcp_bridge, mcp_router, local_mcp_router = build_external_mcp_router(
            local_node=config.node,
            darwin=process.darwin,
            gateway_token_digest=process.local_token_digest,
            clock=process.clock.now,
            allocate_uuid=partial(fresh_agent, process.clock),
            mint_secret=clients.identity.mint_secret,
            hub=clients.signals.hub,
            bridge_identity=clients.identity,
            bridge_prices=usage.usage_ledger.prices,
            on_bridge_model=_bridge_model_persister(
                HostRegistry(home, darwin=process.darwin, now=process.clock.now),
                harness.models,
                worker_identities,
            ),
            writes=writes,
            provider_roster=provider_roster,
            entries=entries,
            fleet=fleet,
            claim_alias=alias_sync.claim_alias,
            delivery=delivery_service,
            schedule_engine=engine,
            default_timezone=process.timezone_name,
            birth_service=birth_service,
            projection=harness.projection,
            loop=asyncio.get_running_loop(),
            issuer_url=config.external_mcp_issuer_url,
            allow_fake_ip_webhooks=config.external_mcp_allow_fake_ip_webhooks,
            agent_calls=agent_calls,
            message_delivery=delivery,
            peer_status=live_status.peer,
            peer_directory=None if peer is None else peer.directory,
            available_harnesses=config.available_harnesses(),
            memory_root=memory_dir(home=process.homes.meiva_home),
            memory_search_uri=config.memory_search_uri,
            memory_semantic=semantic_memory(
                config.memory_search_uri,
                cluster_token=(
                    process.local_token
                    if process.local_token is not None
                    else (None if peer is None else peer.bearer_token)
                ),
            ),
            memory_cluster_token=(
                process.local_token
                if process.local_token is not None
                else (None if peer is None else peer.bearer_token)
            ),
            attached_status=clients.status,
            read_liveness=liveness_link,
            send_schedule_message=HostScheduleSink(delivery, asyncio.get_running_loop()).from_node,
            lifecycle=lifecycle,
            workspaces=workers.workspaces,
        )
        _bind_external_services(sdk, harness, mcp_bridge, memory_dir(home=process.homes.meiva_home))
        sdk.bind_schedules(engine)
        sender_lookup = harness.sender_lookup = timeline_sender_lookup(
            mcp_bridge.labels, fleet.alias
        )
        clients.signals.cloud_delivery = mcp_bridge.inbox_committed
        mcp_bridge.notify = changes_publisher(watch)

        notifications, notifications_link = _host_notifications(
            writes,
            provider_roster,
            displays,
            mcp_bridge.labels.birth,
            fleet.alias,
            harness.projection,
            process.clock.monotonic,
        )
        local_routes = LocalRoutes(
            writes,
            delivery_service,
            provider_roster,
            user,
            inactive_agents=frozenset(entry.agent for entry in config.agents if not entry.activate),
            alias_for=fleet.alias,
            projection=harness.projection,
            numbered_agent=fleet.agent,
            lookup_alias=mcp_bridge.resolve_alias,
            sender_lookup=sender_lookup,
            watch=watch,
            workspaces=workers.workspaces,
            linked_files=process.linked_files,
            questions=HostQuestions(writes, process.clock.now),
            steps=HostSteps(writes, process.clock.now),
            models=harness.models,
            usage_activity=usage.query_activity,
            on_user_send=usage.activity.attention.record_user_send,
            commands=HostCommands(home=process.homes.meiva_home),
            labels=UserLabels(mcp_bridge.labels.birth),
            nest=agent_nester(
                HostRegistry(home, darwin=process.darwin, now=process.clock.now),
                writes,
                worker_identities,
            ),
            birth_displays=displays,
            runtime=runtime_route(harness, provider_roster, worker_identities),
            read_attached_in_conn=clients.status.read_in_conn,
            user_access=mcp_bridge.user,
            attention_focus=usage.activity.attention.record_focus,
            notifications=notifications,
            alias_wanted=alias_sync.wake,
        )
        local_api = build_local_api(
            writes,
            lambda: tuple(active),
            local_routes.apply_user,
            user_activity,
            agent_rows=local_routes.read_agent_rows,
            local_notifications=notifications.local_snapshot,
        )
        op_relay = _user_relay(local_api, peer, notifications_link, liveness_link)
        lifecycle.timeline = local_routes.read_self_timeline

        sched_service = build_schedule_service(
            writes,
            config.node,
            engine,
            process.clock.now,
            agents=lambda: tuple(provider_roster),
            agent_alias=fleet.alias,
        )
        sched_service, sched_peer = _schedule_routes(sched_service, peer)
        _wire_user_access(
            mcp_bridge.user,
            sched_service,
            live_status,
            usage,
            delivery_service,
            peer,
            create_agent_service,
        )
        moves = await compose_moves(workers, shells, mcp_bridge.resolve_alias, peer, fleet)
        extra_routes = _live_extra_routes(
            local_routes, delivery, op_relay, local_api, quiesce, delivery_service
        )
        server = await start_health_server(
            "agent_host",
            config.port,
            home=home,
            image=process.image,
            auth_digests=frozenset({process.local_token_digest}),
            # The move command answers as a stream, so it is not one of the bytes routes.
            extra_routes={
                **extra_routes,
                **moves.local_route(),
                CREATE_SCRIPT_ROUTE: script_creator(engine, sched_service, process.timezone_name),
            },
            body_limits=dict.fromkeys(
                (("POST", RUNTIME_CONFIGURE_PATH), CREATE_SCRIPT_ROUTE), RESTART_REQUEST_LIMIT
            ),
        )
        _ = listeners.push_async_callback(stop_health_server, server)
        local_conversation = LocalConversation(
            writes,
            watch,
            local_routes.agent_by_alias,
            local_routes.read_run,
            LocalFileWatch(workers.workspaces, process.linked_files).follow,
        )
        conversation = _relay_conversation(op_relay, local_conversation)
        files = FileEndpoint(
            LocalFileStreams(writes, workers.workspaces, process.linked_files),
            local_routes.agent_by_alias,
            op_relay,
        )
        roster_streams = await compose_roster_streams(
            listeners,
            tuple(active),
            local_api,
            op_relay,
            alias_sync.wake,
            process,
            balances.read_stored,
        )
        await maybe_start_browser_server(
            tasks,
            listeners,
            _updating_browser(process, quiesce),
            extra_routes,
            mcp_router=mcp_router,
            local_mcp_router=local_mcp_router,
            clock=process.clock,
            open_conversation=(conversation or local_conversation).open,
            open_roster=roster_streams.open,
            open_file=files.open,
        )
        _log.info("Agent Host ready on 127.0.0.1:%s", config.port)
        _start_host_background(
            tasks,
            workers,
            provisioned,
            shells,
            live_status,
            mcp_bridge.hub,
            engine,
            alias_sync,
            stop,
        )

        async def local_activity(query: ActivityRequest) -> ActivitySnapshot:
            snapshot = partial(usage.activity.snapshot, running=delivery_service.running_count)
            return await read_local_activity(snapshot, query)

        if conversation is not None:
            _start_peer_tasks(
                tasks,
                peer,
                home,
                process,
                stop,
                op_relay,
                (
                    *sched_peer,
                    activity_peer_route(config.node, writes.node.known_hosts, local_activity),
                    alias_sync.route(),
                    *create_agent_peers,
                    conversation.route(),
                    roster_streams.route(),
                    files.route(),
                    *moves.peer_routes(),
                ),
            )
        await serve_until(stop)
        _ = quiesce.begin()
        delivery_service.wake_all()
        await listeners.aclose()
        inbox.stop()


def _start_host_background(
    tasks: asyncio.TaskGroup,
    workers: BirthWorkers,
    provisioned: ProvisionedHost,
    shells: HostShells,
    live_status: HostStatusService,
    hub: EventHub,
    engine: HostScheduleEngine,
    alias_sync: FleetAliasSync,
    stop: asyncio.Event,
) -> None:
    workers.start_active(provisioned.bridge_agents | provisioned.cloud_agents)
    _ = tasks.create_task(shells.sweep_loop(stop))
    _ = tasks.create_task(live_status.run(stop))
    _ = tasks.create_task(hub.run_webhook_worker(stop))
    _ = tasks.create_task(run_schedule_engine(engine, stop))
    _ = tasks.create_task(alias_sync.run(stop))


def _start_peer_tasks(
    tasks: asyncio.TaskGroup,
    peer: PeerWorker | None,
    home: Path,
    process: HostProcess,
    stop: asyncio.Event,
    user: UserRelay | None,
    extra_routes: tuple[PeerRoute | StreamPeerRoute, ...],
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
            user=user,
            extra_routes=extra_routes,
        )
    )


async def _start_sdk(
    serving: AsyncExitStack,
    process: HostProcess,
    writes: HostLocalWrites,
    home: Path,
    delivery: AgentMessageDelivery,
) -> HostSDKServer:
    authority = HostSDKServer(
        host_sdk_socket_path(home, serving),
        process.schedules.interpreter,
        process.pid,
        writes,
        delivery,
    )
    return await serving.enter_async_context(serve_host_sdk(authority, euid=process.euid))


def _register_agent_calls(
    process: HostProcess,
    writes: HostLocalWrites,
    turns: DeliveryService,
    delivery: AgentMessageDelivery,
    sdk: HostSDKServer | None,
    peer: PeerWorker | None,
    *,
    projection: ProjectionReader,
    birth_service: ManagedBirthService | None = None,
    attached_status: AttachedRunStatusReader,
    read_liveness: ReadLiveness | None = None,
) -> tuple[PeerWorker | None, AgentPeerCalls | None]:
    if peer is None or sdk is None or not process.config.enable_sdk or process.read_nonce is None:
        return peer, None

    agent_calls = AgentPeerCalls(
        writes,
        turns,
        process.read_nonce,
        delivery,
        projection=projection,
        exchange=peer.exchange,
        remote_birth=None if birth_service is None else birth_service.create_remote_child,
        external_birth=None if birth_service is None else birth_service.create_external_child,
        read_attached_status=attached_status.read_if_attached,
        read_liveness=read_liveness,
        last_contact=partial(read_last_contact, writes.node.host_db),
    )
    return replace(peer, agent_calls=agent_calls), agent_calls


def _user_relay(
    local_api: HostLocalAPI,
    peer: PeerWorker | None,
    notifications: _NotificationRelayLink,
    liveness: AgentLivenessLink,
) -> UserRelay | None:
    """Build the relay and give it to the parts that were composed before it existed."""
    relay = (
        None
        if peer is None
        else UserRelay(local_api, peer.exchange, frozenset(peer.endpoints or {}), peer.directory)
    )
    notifications.relay = relay
    liveness.read = (relay or local_api).agent_liveness
    return relay


def _schedule_routes(
    sched_service: HostSchedulesService, peer: PeerWorker | None
) -> tuple[HostSchedulesService, tuple[PeerRoute, ...]]:
    sched_peer = ()
    if peer is not None:
        sched_service, peer_schedules = bind_schedule_peers(
            sched_service,
            peer.exchange,
            frozenset(peer.endpoints or {}),
        )
        path, handler, limit = peer_schedules.route_spec()
        sched_peer = (PeerRoute(path, handler, limit),)
    return sched_service, sched_peer


def _relay_conversation(
    op_relay: UserRelay | None, local_conversation: LocalConversation
) -> ConversationEndpoint | None:
    return None if op_relay is None else ConversationEndpoint(op_relay, local_conversation)


def _updating_browser(process: HostProcess, quiesce: QuiesceGate) -> BrowserListenerConfig | None:
    browser = process.browser
    return browser and replace(browser, updating=quiesce.updating)


def _balance_offers(balances: LocalSubscriptionBalances) -> tuple[BalanceOffer, ...]:
    return tuple(
        BalanceOffer(provider=provider, account=account) for provider, account in balances.offers()
    )


def _host_status(
    config: HostConfig,
    peer: HostStatusPeer | None,
    balances: LocalSubscriptionBalances,
    known_hosts: frozenset[str],
) -> HostStatusService:
    bound = (
        None
        if peer is None
        else replace(
            peer,
            local_balances=balances.read,
            local_offers=partial(_balance_offers, balances),
            local_refresh=balances.refresh,
            harnesses=tuple(map(Harness, config.available_harnesses())),
        )
    )
    return HostStatusService(
        config.node,
        known_hosts,
        balances.clock,
        bound,
        balances.read,
        partial(_balance_offers, balances),
        balances.refresh,
    )
