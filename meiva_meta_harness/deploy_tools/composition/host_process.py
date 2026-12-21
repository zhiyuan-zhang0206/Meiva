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
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.peer import HostDeliverFn
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.schedule_engine import (
    HostScheduleDatabases,
    HostScheduleSink,
    build_schedule_service,
    reconcile_builtins_at_start,
    release_builtins,
    run_schedule_engine,
    script_launch,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.capability import (
    UserAccess,
    UserLabels,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    RUNTIME_CONFIGURE_PATH,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig, HostConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.subscription_balances import (
    LocalSubscriptionBalances,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import (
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
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.events import (
    BridgeBackgroundStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
    build_external_mcp_router,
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
from meiva_meta_harness.agent_host.invocation.host_runtime.provision import (
    ProvisionedHost,
    ensure_bridge_workspace,
)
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
    start_birth_service,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.create_agent import (
    HostCreateAgentService,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_build import host_delivery
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_process import HostProcess
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.local_boot import (
    PreparedClients,
    prepare_host,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.queue_workers import (
    QueueWake,
    sweep_queues,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.standing_context import (
    standing_context,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    agent_alias,
    birth_displays,
    birth_labels,
    timeline_sender_lookup,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.conversation import (
    LocalConversation,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.host_status import (
    HostStatusService,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.live_chat import (
    ConversationStreams,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
    WorkerIdentity,
)
from meiva_meta_harness.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    HostSchedulesService,
)
from meiva_meta_harness.agent_host.lifecycle.instance import HeldInstanceLock
from meiva_meta_harness.browser_http.external_mcp import EventHub
from meiva_meta_harness.browser_http.notification_wire import NotificationSnapshot
from meiva_meta_harness.browser_http.server import BrowserListenerConfig, maybe_start_browser_server
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal
from meiva_meta_harness.domain.peer_contract.legacy_aliases import LegacyAgentAliases
from meiva_meta_harness.fleet.activity import activity_peer_route, pull_activity
from meiva_meta_harness.fleet.agents.agent_calls import AgentPeerCalls
from meiva_meta_harness.fleet.agents.agent_message_http import unconfigured_exchange
from meiva_meta_harness.fleet.aliases import RemoteAliases
from meiva_meta_harness.fleet.config import PeerConfig
from meiva_meta_harness.fleet.host_status import HostStatusPeer
from meiva_meta_harness.fleet.listener import PeerRoute, StreamPeerRoute
from meiva_meta_harness.fleet.runtime import PeerWorker, serve_peer_worker, start_peer_worker
from meiva_meta_harness.fleet.schedules import bind_schedule_peers
from meiva_meta_harness.fleet.user.conversation import ConversationEndpoint
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.host.net.peer_exchange import HOST_QUIESCE_PATH

from .create_agent import compose_create_agent_service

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
        timezone=process.system_timezone if isinstance(process.system_timezone, str) else None,
        now=process.clock.now(),
    )
    return builtins


def _combined_schedule_work(
    delivery_service: DeliveryService,
    now_epoch: Callable[[], float],
) -> tuple[BridgeBackgroundStore, Callable[[UUID], tuple[BackgroundItem, ...]]]:
    bridge_background = BridgeBackgroundStore()

    def schedule_work(agent: UUID) -> tuple[BackgroundItem, ...]:
        managed_items = delivery_service.schedule_work(agent)
        bridge_items = bridge_background.pending_for(agent, now=now_epoch())
        return (*managed_items, *bridge_items) if bridge_items else managed_items

    return bridge_background, schedule_work


def _attached_displays(
    base_displays: Callable[[UUID], bool],
    attached_agents: frozenset[UUID],
    clients: PreparedClients,
) -> Callable[[UUID], bool]:
    def displays(agent: UUID) -> bool:
        return base_displays(agent) and (
            agent not in attached_agents or clients.identity.active_binding(agent) is not None
        )

    return displays


def _initial_workspaces(
    agents: list[AgentConfig],
    provisioned: ProvisionedHost,
) -> dict[UUID, Path]:
    return {
        entry.agent: provisioned.workspaces.get(entry.agent, entry.workspace)
        for entry in agents
        if entry.agent not in provisioned.record_free_agents
    }


def _ensure_configured_bridge_workspace(
    agents: list[AgentConfig],
    agent: UUID,
    *,
    home: Path,
) -> Path:
    entry = next((item for item in agents if item.agent == agent), None)
    if entry is None:
        raise ValueError("Agent has no configured Bridge workspace")
    others = tuple(
        other.workspace for other in agents if other.agent != agent and not other.record_free
    )
    return ensure_bridge_workspace(entry.workspace, home=home, other_workspaces=others)


def _steps_publisher(watch: ConversationStreams) -> Callable[[UUID], None]:
    loop = asyncio.get_running_loop()

    def publish(agent: UUID) -> None:
        _ = loop.call_soon_threadsafe(watch.invalidate, agent)

    return publish


def _live_extra_routes(
    local_routes: LocalRoutes,
    delivery: AgentMessageDelivery | None,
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
    user_access.status = live_status.read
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
    client_owned = provisioned.attached_agents | provisioned.record_free_agents
    async with AsyncExitStack() as serving:
        peer = await start_peer_worker(
            serving,
            peer_config,
            writes,
            home,
            wake_outbox=local.outbox.wake,
            timeout_s=_PEER_TIMEOUT_S,
            clock=process.clock.now,
        )
        delivery = (
            peer.delivery
            if peer is not None
            else None
            if local.managed is None and not client_owned
            else AgentMessageDelivery(writes, local.outbox.wake)
        )
        watch = ConversationStreams()
        shells = HostShells(writes, home, process.clock.now, token_factory=process.read_nonce)
        lifecycle = LifecycleAccess(shells=shells)
        sdk = await _start_sdk(
            serving,
            process,
            writes,
            home,
            provisioned.aliases,
            delivery,
        )
        harness = open_runtime_harnesses(
            local.runtime,
            local.harness_configs,
            local.make_settings,
            process.clock,
            sdk.tools if config.enable_sdk else None,
        )
        if process.meiva_harness_fallbacks is not None:
            harness.prepare_meiva_harness = process.meiva_harness_fallbacks.prepare
        usage = await asyncio.to_thread(
            prepare_usage_services,
            local.balance_db.host_db,
            config,
            home,
            writes,
            provisioned.aliases,
            process.clock.now,
            darwin=process.darwin,
            list_agents=lambda: tuple(local.active),
            mint_span_id=lambda: str(fresh_agent(process.clock)),
            system_timezone=process.system_timezone,
        )
        delivery_service, provider_roster, quiesce, recover_startup = host_delivery(
            writes, process, home, local.active - client_owned, harness, sdk, watch, usage
        )
        provider_roster.update(
            {entry.agent: entry.harness for entry in config.agents if entry.agent in client_owned}
        )
        for agent in local.active - client_owned:
            await recover_startup(agent)
        await _run_live_services(
            home,
            process,
            local.managed,
            provisioned,
            writes,
            stop,
            local.active,
            local.inbox,
            local.outbox,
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
    harness.standing_context = standing_context(harness.store.entries, bridge, shared_memory)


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


def _peer_host_deliver(peer: PeerWorker | None) -> HostDeliverFn | None:
    if peer is None or peer.host_deliver is None:
        return None
    return peer.host_deliver.deliver


async def _run_live_services(
    home: Path,
    process: HostProcess,
    managed: ManagedBirthState | None,
    provisioned: ProvisionedHost,
    writes: HostLocalWrites,
    stop: asyncio.Event,
    active: set[UUID],
    inbox: QueueWake,
    outbox: QueueWake,
    user: OriginPrincipal,
    delivery: AgentMessageDelivery | None,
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
    worker_identities = await asyncio.to_thread(
        user_worker_identities,
        config,
        provisioned.aliases,
        provider_roster,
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
            unconfigured_exchange if peer is None else peer.exchange,
            harness,
            delivery_service,
            provider_roster,
            usage.births,
            worker_identities,
            _initial_workspaces(config.agents, provisioned),
        )
        remote_aliases = RemoteAliases()
        birth_service = await start_birth_service(
            managed, sdk, provisioned, workers, historical_numbers=remote_aliases
        )
        bridge_background, schedule_work = _combined_schedule_work(
            delivery_service, lambda: process.clock.now().timestamp()
        )
        displays = _attached_displays(
            birth_displays(config.agents, usage.births), provisioned.attached_agents, clients
        )
        user_activity = UserActivity(
            writes,
            provider_roster,
            provisioned.aliases,
            schedule_work,
            harness.models,
            worker_identities,
            shells.active_count,
            shells.active_rows,
            birth_labels=birth_labels(config.agents, usage.births),
            birth_displays=displays,
            context_usage=harness.initial.context_usage_store.get,
            read_attached_in_conn=clients.status.read_in_conn,
            has_bridge_binding=lambda agent: clients.identity.active_binding(agent) is not None,
            running_turn_id=delivery_service.running_turn_id,
            has_workspace=lambda agent: agent in workers.workspaces,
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
            remote_aliases=remote_aliases,
            attached_status=clients.status,
            read_active=user_activity.is_agent_active,
        )
        live_status = _host_status(
            config, None if peer is None else peer.status, balances, writes.node.known_hosts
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
        )
        if peer is not None:
            peer = replace(peer, status=live_status.peer)
        builtins = await _reconcile_builtins(process, writes)
        engine = HostScheduleEngine(
            HostScheduleDatabases(writes, lambda: tuple(active)),
            HostScheduleSink(writes, delivery),
            script_launch(process.schedules, sdk_socket=sdk.path, builtins=builtins),
            process.clock.now,
            timers=process.clock.timers,
            register_process=sdk.register_schedule_process,
        )
        mcp_bridge, mcp_router = build_external_mcp_router(
            state_dir=home / "state",
            local_node=config.node,
            darwin=process.darwin,
            gateway_token_digest=process.local_token_digest,
            clock=process.clock.now,
            allocate_uuid=partial(fresh_agent, process.clock),
            mint_secret=clients.identity.mint_secret,
            hub=clients.signals.hub,
            bridge_identity=clients.identity,
            bridge_background=bridge_background,
            bridge_prices=usage.usage_ledger.prices,
            on_bridge_model=_bridge_model_persister(
                HostRegistry(home, darwin=process.darwin, now=process.clock.now),
                harness.models,
                worker_identities,
            ),
            writes=writes,
            provider_roster=provider_roster,
            aliases=provisioned.aliases,
            delivery=delivery_service,
            schedule_engine=engine,
            default_timezone=_timezone_name(process),
            birth_service=birth_service,
            projection=harness.projection,
            loop=asyncio.get_running_loop(),
            issuer_url=config.external_mcp_issuer_url,
            allow_fake_ip_webhooks=config.external_mcp_allow_fake_ip_webhooks,
            host_deliver=_peer_host_deliver(peer),
            agent_calls=agent_calls,
            message_outbox=_capability_outbox(process, delivery),
            peer_status=live_status.peer,
            peer_directory=None if peer is None else peer.directory,
            managed_births=usage.births,
            configured_agents=config.agents,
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
            read_active=user_activity.is_agent_active,
            send_schedule_message=HostScheduleSink(writes, delivery).from_node,
            steps_notify=_steps_publisher(watch),
            lifecycle=lifecycle,
            workspaces=workers.workspaces,
            ensure_bridge_workspace=partial(
                _ensure_configured_bridge_workspace, config.agents, home=home
            ),
            register_bridge_workspace=workers.workspaces.__setitem__,
        )
        _bind_external_services(sdk, harness, mcp_bridge, memory_dir(home=process.homes.meiva_home))
        sdk.bind_schedules(engine)
        sender_lookup = harness.sender_lookup = timeline_sender_lookup(
            mcp_bridge.labels,
            usage.births,
            provisioned.aliases,
            birth_service,
        )
        clients.signals.cloud_delivery = mcp_bridge.inbox_committed
        mcp_bridge.notify = _steps_publisher(watch)

        notifications, notifications_link = _host_notifications(
            writes,
            provider_roster,
            displays,
            mcp_bridge.labels.birth,
            lambda agent: agent_alias(agent, provisioned.aliases, usage.births),
            harness.projection,
            process.clock.monotonic,
        )
        local_routes = LocalRoutes(
            writes,
            delivery_service,
            provider_roster,
            user,
            inactive_agents=frozenset(entry.agent for entry in config.agents if not entry.activate),
            aliases=provisioned.aliases,
            managed_births=usage.births,
            projection=harness.projection,
            lookup_number=mcp_bridge.resolve_alias,
            sender_lookup=sender_lookup,
            watch=watch,
            workspaces=workers.workspaces,
            linked_files=process.linked_files,
            questions=HostQuestions(writes, process.clock.now),
            steps=HostSteps(writes, process.clock.now, _steps_publisher(watch)),
            models=harness.models,
            usage_activity=usage.query_activity,
            on_user_send=usage.observe_user_send,
            commands=HostCommands(home=process.homes.meiva_home, environ=process.environ),
            labels=UserLabels(mcp_bridge.labels.birth),
            birth_displays=displays,
            runtime=runtime_route(harness, provider_roster, worker_identities),
            active_bridge_binding=clients.identity.active_binding,
            schedule_work=schedule_work,
            shell_counts=shells.active_count,
            has_active_descendant=user_activity.has_active_descendant,
            user_access=mcp_bridge.user,
            attention_focus=usage.activity.attention.record_focus,
            notifications=notifications,
        )
        local_api = await build_local_api(
            config,
            writes,
            lambda: tuple(active),
            local_routes.apply_user,
            user_activity,
            agent_rows=local_routes.read_agent_rows,
            local_notifications=notifications.local_snapshot,
        )
        op_relay = _user_relay(local_api, peer)
        notifications_link.relay = op_relay
        lifecycle.timeline = local_routes.read_self_timeline

        sched_service = build_schedule_service(
            writes,
            config.node,
            engine,
            home,
            process.clock.now,
            agents=lambda: tuple(provider_roster),
            agent_alias=lambda agent: sender_lookup(agent)[1],
            delivery=delivery,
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
        extra_routes = _live_extra_routes(
            local_routes, delivery, op_relay, local_api, quiesce, delivery_service
        )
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
        local_conversation = LocalConversation(writes, watch, local_routes.agent_by_alias)
        conversation = _relay_conversation(op_relay, local_conversation)
        browser_cfg = _updating_browser(process, quiesce)
        await maybe_start_browser_server(
            tasks,
            listeners,
            browser_cfg,
            extra_routes,
            mcp_router=mcp_router,
            clock=process.clock,
            open_conversation=(conversation or local_conversation).open,
        )
        _log.info("Agent Host ready on 127.0.0.1:%s", config.port)
        _start_host_background(
            tasks,
            workers,
            provisioned,
            inbox,
            outbox,
            shells,
            live_status,
            mcp_bridge.hub,
            engine,
            stop,
        )

        async def local_activity(query: ActivityRequest) -> ActivitySnapshot:
            snapshot = partial(usage.activity.snapshot, running=delivery_service.running_count)
            return await read_local_activity(snapshot, query)

        usage_peer = activity_peer_route(config.node, writes.node.known_hosts, local_activity)
        if conversation is not None:
            _start_peer_tasks(
                tasks,
                peer,
                home,
                process,
                stop,
                op_relay,
                (*sched_peer, usage_peer, *create_agent_peers, conversation.route()),
            )
        _ = await stop.wait()
        quiesce.shutdown(delivery_service.cancel_for_shutdown)
        await listeners.aclose()
        inbox.stop()
        outbox.stop()


def _start_host_background(
    tasks: asyncio.TaskGroup,
    workers: BirthWorkers,
    provisioned: ProvisionedHost,
    inbox: QueueWake,
    outbox: QueueWake,
    shells: HostShells,
    live_status: HostStatusService,
    hub: EventHub,
    engine: HostScheduleEngine,
    stop: asyncio.Event,
) -> None:
    workers.start_active(provisioned.attached_agents | provisioned.record_free_agents)
    _ = tasks.create_task(sweep_queues(inbox, outbox, stop))
    _ = tasks.create_task(shells.sweep_loop(stop))
    _ = tasks.create_task(live_status.sync_loop(stop))
    _ = tasks.create_task(hub.run_webhook_worker(stop))
    _ = tasks.create_task(run_schedule_engine(engine, stop))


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
    ctx = process.config, process.config_path, process.user_home, process.euid
    _ = tasks.create_task(
        serve_peer_worker(
            peer,
            home,
            process.image,
            stop,
            poll_s=poll_s,
            user=user,
            clock=process.clock.now,
            extra_routes=extra_routes,
            deploy_context=ctx,
            supervisor=process.supervisor,
        )
    )


async def _start_sdk(
    serving: AsyncExitStack,
    process: HostProcess,
    writes: HostLocalWrites,
    home: Path,
    aliases: LegacyAgentAliases | None,
    delivery: AgentMessageDelivery | None,
) -> HostSDKServer:
    authority = HostSDKServer(
        host_sdk_socket_path(home, serving),
        process.schedules.interpreter,
        process.pid,
        writes,
        delivery,
        aliases,
    )
    return await serving.enter_async_context(serve_host_sdk(authority, euid=process.euid))


def _register_agent_calls(
    process: HostProcess,
    writes: HostLocalWrites,
    turns: DeliveryService,
    delivery: AgentMessageDelivery | None,
    sdk: HostSDKServer | None,
    peer: PeerWorker | None,
    *,
    projection: ProjectionReader,
    birth_service: ManagedBirthService | None = None,
    remote_aliases: RemoteAliases,
    attached_status: AttachedRunStatusReader,
    read_active: Callable[[UUID], Awaitable[bool]] | None = None,
) -> tuple[PeerWorker | None, AgentPeerCalls | None]:
    if peer is None or sdk is None or not process.config.enable_sdk or process.read_nonce is None:
        return peer, None

    def on_remote_child(agent: UUID, alias: int) -> None:
        if birth_service is not None:
            remote_aliases.remember(birth_service, agent, alias)

    agent_calls = AgentPeerCalls(
        writes,
        turns,
        process.read_nonce,
        delivery,
        projection=projection,
        exchange=peer.exchange,
        remote_birth=None
        if birth_service is None
        else partial(remote_aliases.receive_birth, birth_service),
        external_birth=None if birth_service is None else birth_service.create_external_child,
        on_remote_child=on_remote_child,
        read_attached_status=attached_status.read_if_attached,
        read_active=read_active,
    )
    return replace(peer, agent_calls=agent_calls), agent_calls


def _user_relay(local_api: HostLocalAPI, peer: PeerWorker | None) -> UserRelay | None:
    return (
        None
        if peer is None
        else UserRelay(local_api, peer.exchange, frozenset(peer.endpoints or {}), peer.directory)
    )


def _schedule_routes(
    sched_service: HostSchedulesService, peer: PeerWorker | None
) -> tuple[HostSchedulesService, tuple[PeerRoute, ...]]:
    sched_peer = ()
    if peer is not None:
        sched_service, peer_schedules = bind_schedule_peers(
            sched_service,
            peer.exchange,
            frozenset(peer.endpoints or {}),
            single_owner_schedules=peer.config.single_owner_schedules,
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


def _capability_outbox(
    process: HostProcess, delivery: AgentMessageDelivery | None
) -> AgentMessageDelivery | None:
    return delivery if process.config.enable_sdk and process.read_nonce is not None else None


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
            harnesses=tuple(map(Harness, config.available_harnesses())),
        )
    )
    return HostStatusService(
        config.node,
        known_hosts,
        balances.clock,
        bound,
        balances.read,
        partial(
            balances.refresh_loop,
            should_skip=None if bound is None else bound.should_skip_probe,
            initial_delay_s=0.0 if bound is None else bound.initial_probe_delay_s(),
        ),
    )
