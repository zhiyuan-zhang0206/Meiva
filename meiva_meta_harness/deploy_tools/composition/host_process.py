import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.host.health import HOST_NAME
from base.api_contracts.host.host_capability_wire import RESTART_REQUEST_LIMIT
from base.daemon.health import RouteHandler, start_health_server, stop_health_server
from base.daemon.side_services import SideServices
from base.lm.harness.session import BackgroundItem
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from base.paths import memory_dir
from meiva.support.host_sdk import SpawnAgent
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
    script_launch,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.capability import (
    UserAccess,
    UserLabels,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    RUNTIME_CONFIGURE_PATH,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import NodeConfig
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
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.auto_label.service import (
    AutoLabelService,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    build_external_mcp_router,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.file_routes import (
    LocalFileStreams,
    LocalFileWatch,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.fork import (
    HostForkService,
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
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.inherited_memory import (
    InheritedMemoryLink,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.local_boot import (
    PreparedClients,
    PreparedHost,
    prepare_host,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.queue_workers import (
    QueueWake,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_calls import (
    ReadLiveness,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    birth_displays,
    birth_fork_sources,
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
)
from meiva_meta_harness.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    HostSchedulesService,
)
from meiva_meta_harness.agent_host.lifecycle.instance import HeldInstanceLock
from meiva_meta_harness.agent_host.lifecycle.local_token import check_local_mcp_token
from meiva_meta_harness.browser_http.notification_wire import NotificationSnapshot
from meiva_meta_harness.browser_http.server import BrowserListenerConfig, serve_browser
from meiva_meta_harness.deploy_tools.composition.roster_streams import (
    changes_publisher,
    compose_roster_streams,
)
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal
from meiva_meta_harness.fleet.activity import activity_peer_route, pull_activity
from meiva_meta_harness.fleet.agents.agent_calls import AgentPeerCalls
from meiva_meta_harness.fleet.config import PeerConfig
from meiva_meta_harness.fleet.host_status import HostStatusPeer
from meiva_meta_harness.fleet.listener import PeerRoute
from meiva_meta_harness.fleet.runtime import PeerWorker, start_peer_worker
from meiva_meta_harness.fleet.schedules import bind_schedule_peers
from meiva_meta_harness.fleet.user.conversation import ConversationEndpoint
from meiva_meta_harness.fleet.user.file_stream import FileEndpoint
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.host.net.peer_exchange import HOST_QUIESCE_PATH

from .births import start_births
from .create_agent import compose_create_agent_service
from .fork import ForkHooks, bind_fork_service, run_remote_fork
from .host_side_services import (
    side_health,
    start_browser,
    start_peer_listener,
    start_side_services,
)
from .inherited import compose_inherited_memory
from .moves import compose_moves
from .nesting import nested_agent_writer

_log = logging.getLogger(__name__)
_PEER_TIMEOUT_S = 5.0


@dataclass(slots=True)
class _NotificationRelayLink:
    relay: UserRelay | None = None

    async def read(self) -> tuple[tuple[NotificationSnapshot, ...], tuple[str, ...]]:
        relay = self.relay
        return ((), ()) if relay is None else await relay.peer_notifications()


def _auto_label_service(
    listeners: AsyncExitStack,
    writes: HostLocalWrites,
    registry: HostRegistry,
    birth_label: Callable[[UUID], str | None],
    process: HostProcess,
    watch: ConversationStreams,
) -> AutoLabelService:
    auto_label = AutoLabelService(
        writes,
        birth_label=birth_label,
        is_top_level=lambda agent: (
            (entry := registry.agents.get(agent)) is not None and entry.parent is None
        ),
        api_key=process.credentials.get("DEEPSEEK_API_KEY"),
        on_labeled=watch.changed,
    )
    _ = listeners.push_async_callback(auto_label.close)
    return auto_label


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


def _combined_schedule_work(
    delivery_service: DeliveryService,
    clients: PreparedClients,
    now_epoch: Callable[[], float],
) -> Callable[[Sequence[UUID]], Awaitable[dict[UUID, tuple[BackgroundItem, ...]]]]:
    async def schedule_work(agents: Sequence[UUID]) -> dict[UUID, tuple[BackgroundItem, ...]]:
        now = now_epoch()
        found = delivery_service.schedule_work_batch(agents, now=now)
        bridge = [a for a in agents if a in clients.signals.bridge_agents]
        if bridge:
            extra = await asyncio.to_thread(clients.status.background_work_batch, bridge, now=now)
            found.update({a: (*found.get(a, ()), *items) for a, items in extra.items()})
        return found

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
    user_access.balances_refresh = live_status.refresh_balances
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
        shells = HostShells(writes, home, process.clock.now, token_factory=process.read_nonce)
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
        inherited_link = InheritedMemoryLink()
        fork_hooks = ForkHooks()
        delivery_service, provider_roster, quiesce = host_delivery(
            writes,
            process,
            home,
            local.active - client_run,
            harness,
            sdk,
            watch,
            usage,
            turn_start=inherited_link.request_fill,
            has_pending_fork=fork_hooks.has_pending,
            drain_pending_forks=fork_hooks.drain_pending,
        )
        provider_roster.update(
            {agent: local.registry.agents[agent].harness for agent in client_run}
        )
        try:
            await _run_live_services(
                home,
                process,
                local.registry,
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
                inherited_link,
                fork_hooks,
                checks=_opened_beside(home, local),
                no_agent_database_opens=local.no_agent_database_opens,
            )
        finally:
            writes.close()


def _opened_beside(home: Path, local: PreparedHost) -> dict[str, Callable[[], None]]:
    """What sessions and new Agents need of the disk, which no turn does."""
    identity, managed = local.clients.identity, local.managed
    token = partial(check_local_mcp_token, home, identity.mint_secret, identity.local_token)
    checks = {"skills": local.skills.check, "local sessions": token}
    return checks if managed is None else {**checks, "new Agents": managed.check}


def _schedule_engine(
    process: HostProcess,
    registry: HostRegistry,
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
            agent_workspace=registry.workspaces.__getitem__,
        ),
        process.clock.now,
        timers=process.clock.timers,
        process_control=SYSTEM_PROCESS_CONTROL,
        register_process=sdk.register_schedule_process,
    )
    workers.release_schedules = engine.release
    return engine


async def _run_live_services(
    home: Path,
    process: HostProcess,
    registry: HostRegistry,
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
    inherited_link: InheritedMemoryLink,
    fork_hooks: ForkHooks,
    *,
    checks: Mapping[str, Callable[[], None]],
    no_agent_database_opens: bool,
) -> None:
    config = process.config
    worker_identities = user_worker_identities(registry, provider_roster, harness.running_model)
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
        displays, liveness_link, shown_labels = (
            _attached_displays(birth_displays(registry.agents), clients),
            AgentLivenessLink(),
            birth_labels(registry.agents),
        )
        fork_service, _fork_agent, _user_fork = bind_fork_service(
            process=process,
            registry=registry,
            writes=writes,
            births=birth_service,
            delivery_service=delivery_service,
            harness=harness,
            fleet=fleet,
            shown_labels=shown_labels,
            user=user,
            inbox=inbox,
            fork_hooks=fork_hooks,
        )

        user_activity = UserActivity(
            writes,
            provider_roster,
            fleet.alias,
            schedule_work,
            registry.view(harness.live_model),
            worker_identities,
            shells.active_counts,
            shells.active_rows,
            birth_labels=shown_labels,
            birth_displays=displays,
            birth_fork_sources=birth_fork_sources(registry.agents),
            context_usage=harness.initial.context_usage_store.get,
            read_attached_in_conn=clients.status.read_in_conn,
            has_bridge_binding=lambda agent: clients.identity.active_binding(agent) is not None,
            running_turn_id=delivery_service.running_turn_id,
            has_workspace=lambda agent: agent in registry.workspaces,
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
            fork_service=fork_service,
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
            lifecycle,
            writes.node.known_hosts,
            birth_service,
            peer,
            catalogue,
        )
        if peer is not None:
            peer = replace(peer, status=live_status.peer)
        engine = _schedule_engine(process, registry, writes, workers, delivery, sdk)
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
            on_bridge_model=registry.update_model,
            writes=writes,
            provider_roster=provider_roster,
            entries=registry.agents,
            fleet=fleet,
            claim_alias=alias_sync.claim_alias,
            delivery=delivery_service,
            schedule_engine=engine,
            default_timezone=_timezone_name(process),
            birth_service=birth_service,
            fork_agent=_fork_agent,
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
            workspaces=registry.workspaces,
            chrome_home=process.homes.meiva_home if config.has_shared_browser else None,
        )
        inherited, ancestor_peer = compose_inherited_memory(
            process,
            peer,
            harness,
            writes,
            sdk,
            mcp_bridge,
            memory_dir(home=process.homes.meiva_home),
            inherited_link,
        )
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
            alias_for=fleet.alias,
            projection=harness.projection,
            numbered_agent=fleet.agent,
            lookup_alias=mcp_bridge.resolve_alias,
            sender_lookup=sender_lookup,
            watch=watch,
            workspaces=registry.workspaces,
            linked_files=process.linked_files,
            questions=HostQuestions(writes, process.clock.now),
            steps=HostSteps(writes, process.clock.now),
            models=registry.view(harness.live_model),
            waiting=harness.waiting,
            usage_activity=usage.query_activity,
            on_user_send=usage.activity.attention.record_user_send,
            commands=HostCommands(home=process.homes.meiva_home),
            labels=UserLabels(mcp_bridge.labels.birth),
            nest=nested_agent_writer(registry, writes, inherited, delivery_service.notify_timeline),
            fork=_user_fork,
            birth_displays=displays,
            runtime=runtime_route(harness, provider_roster),
            read_attached_in_conn=clients.status.read_in_conn,
            user_access=mcp_bridge.user,
            attention_focus=usage.activity.attention.record_focus,
            notifications=notifications,
            alias_wanted=alias_sync.wake,
            auto_label=_auto_label_service(
                listeners, writes, registry, mcp_bridge.labels.birth, process, watch
            ),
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
        moves = await compose_moves(
            workers, registry, shells, mcp_bridge.resolve_alias, peer, fleet
        )
        extra_routes = _live_extra_routes(
            local_routes, delivery, op_relay, local_api, quiesce, delivery_service
        )
        local_conversation = LocalConversation(
            writes,
            watch,
            local_routes.agent_by_alias,
            local_routes.read_run,
            LocalFileWatch(registry.workspaces, process.linked_files).follow,
        )
        conversation = _relay_conversation(op_relay, local_conversation)
        files = FileEndpoint(
            LocalFileStreams(writes, registry.workspaces, process.linked_files),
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
        side = await start_side_services(
            SideServices(tasks, stop, config.poll_s),
            process,
            shells,
            usage,
            live_status,
            mcp_bridge.hub,
            engine,
            writes,
            alias_sync,
            timezone=_timezone_name(process),
            checks=checks,
        )
        browsing = start_browser(
            side,
            _updating_browser(process, quiesce),
            partial(
                serve_browser,
                routes=extra_routes,
                stop=stop,
                mcp_router=mcp_router,
                local_mcp_router=local_mcp_router,
                clock=process.clock,
                open_conversation=(conversation or local_conversation).open,
                open_roster=roster_streams.open,
                open_file=files.open,
            ),
        )
        if peer is not None and conversation is not None:
            start_peer_listener(
                side,
                peer,
                home,
                process,
                stop,
                op_relay,
                (
                    *sched_peer,
                    ancestor_peer,
                    _activity_route(writes, usage, delivery_service),
                    alias_sync.route(),
                    *create_agent_peers,
                    conversation.route(),
                    roster_streams.route(),
                    files.route(),
                    *moves.peer_routes(),
                ),
                alias_sync,
            )
        server = await start_health_server(
            HOST_NAME,
            config.port,
            home=home,
            image=process.image,
            auth_digests=frozenset({process.local_token_digest}),
            # The move command answers as a stream, so it is not one of the bytes routes.
            extra_routes={**extra_routes, **moves.local_route()},
            # Every side service is named by now, so whoever reads this sees all of them.
            extra=lambda: side_health(
                side,
                writes,
                no_agent_database_opens=no_agent_database_opens,
                quiescing=quiesce.is_quiescing(),
            ),
            body_limits={("POST", RUNTIME_CONFIGURE_PATH): RESTART_REQUEST_LIMIT},
        )
        _ = listeners.push_async_callback(stop_health_server, server)
        workers.start_active(provisioned.bridge_agents | provisioned.cloud_agents)
        _log.info("Agent Host ready on 127.0.0.1:%s", config.port)
        await serve_until(stop)
        _ = quiesce.begin()
        delivery_service.wake_all()
        # Browsers are let go before the streams and routes that answer them.
        _ = await asyncio.gather(*browsing)
        await listeners.aclose()
        inbox.stop()


def _activity_route(
    writes: HostLocalWrites, usage: HostUsageServices, delivery_service: DeliveryService
) -> PeerRoute:
    async def local_activity(query: ActivityRequest) -> ActivitySnapshot:
        snapshot = partial(usage.activity.snapshot, running=delivery_service.running_count)
        return await read_local_activity(snapshot, query)

    return activity_peer_route(writes.node.local_node, writes.node.known_hosts, local_activity)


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
    fork_service: HostForkService | None = None,
    attached_status: AttachedRunStatusReader,
    read_liveness: ReadLiveness | None = None,
) -> tuple[PeerWorker | None, AgentPeerCalls | None]:
    if peer is None or sdk is None or not process.config.enable_sdk or process.read_nonce is None:
        return peer, None

    async def _remote_birth(parent: UUID, request: SpawnAgent) -> tuple[UUID, int | None]:
        if request.fork_from is not None:
            return await run_remote_fork(fork_service, parent, request)
        if birth_service is None:
            raise RuntimeError("Remote spawn is unavailable on this node")
        return await birth_service.create_remote_child(parent, request)

    async def _external_birth(request: SpawnAgent, *, spawner: UUID) -> tuple[UUID, int | None]:
        if request.fork_from is not None:
            return await run_remote_fork(fork_service, spawner, request)
        if birth_service is None:
            raise RuntimeError("Remote spawn is unavailable on this node")
        return await birth_service.create_external_child(request, spawner=spawner)

    agent_calls = AgentPeerCalls(
        writes,
        turns,
        process.read_nonce,
        delivery,
        projection=projection,
        exchange=peer.exchange,
        remote_birth=None if birth_service is None and fork_service is None else _remote_birth,
        external_birth=None if birth_service is None and fork_service is None else _external_birth,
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


def _timezone_name(process: HostProcess) -> str | None:
    return process.system_timezone if isinstance(process.system_timezone, str) else None


def _updating_browser(process: HostProcess, quiesce: QuiesceGate) -> BrowserListenerConfig | None:
    browser = process.browser
    return browser and replace(browser, updating=quiesce.updating)


def _balance_offers(balances: LocalSubscriptionBalances) -> tuple[BalanceOffer, ...]:
    return tuple(
        BalanceOffer(provider=provider, account=account) for provider, account in balances.offers()
    )


def _host_status(
    config: NodeConfig,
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
            local_refresh=balances.refresh_checked,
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
        balances.refresh_checked,
    )
