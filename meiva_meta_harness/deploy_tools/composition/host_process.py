import asyncio
import logging
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import datetime
from functools import partial
from pathlib import Path
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.host.health import HOST_NAME
from base.api_contracts.host.host_capability_wire import RESTART_REQUEST_LIMIT
from base.daemon.health import start_health_server, stop_health_server
from base.daemon.side_services import SideServices
from base.host.env.port_table import FIXED_PORTS
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from base.paths import chrome_mcp_socket, computer_mcp_socket, memory_dir
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.birth import (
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
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    RUNTIME_CONFIGURE_PATH,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import NodeConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    FleetAliasStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.subscription_balances import (
    LocalSubscriptionBalances,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import AgentLivenessLink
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
    build_external_mcp_router,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.host_shells import (
    HostShells,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeHarnesses,
    open_runtime_harnesses,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provision import ProvisionedHost
from meiva_meta_harness.agent_host.invocation.host_runtime.quiesce import QuiesceGate
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.routes import user_worker_identities
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk_socket import (
    host_sdk_socket_path,
    serve_host_sdk,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.birth_workers import BirthWorkers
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
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.queue_workers import QueueWake
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    birth_displays,
    birth_labels,
    timeline_sender_lookup,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.host_status import (
    BalanceOffer,
    HostStatusService,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.live_chat import (
    ConversationStreams,
)
from meiva_meta_harness.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    HostSchedulesService,
)
from meiva_meta_harness.agent_host.lifecycle.instance import HeldInstanceLock
from meiva_meta_harness.agent_host.lifecycle.local_token import check_local_mcp_token
from meiva_meta_harness.browser_http.server import BrowserListenerConfig, serve_browser
from meiva_meta_harness.deploy_tools.composition.roster_streams import (
    changes_publisher,
    compose_roster_streams,
)
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal
from meiva_meta_harness.domain.to_user.markdown_images import MarkdownImageCache
from meiva_meta_harness.fleet.activity import activity_peer_route
from meiva_meta_harness.fleet.config import PeerConfig
from meiva_meta_harness.fleet.fleet_activity import (
    FleetActivityPeer,
    build_local_fleet_activity_reader,
)
from meiva_meta_harness.fleet.host_status import HostStatusPeer
from meiva_meta_harness.fleet.listener import PeerRoute
from meiva_meta_harness.fleet.runtime import PeerWorker, start_peer_worker
from meiva_meta_harness.fleet.schedules import bind_schedule_peers

from .agent_calls import register_agent_calls
from .births import start_births
from .create_agent import compose_create_agent_service
from .fork import ForkHooks, bind_fork_service
from .host_side_services import (
    side_health,
    start_browser,
    start_desktop_peer,
    start_peer_listener,
    start_side_services,
)
from .inherited import compose_inherited_memory
from .moves import compose_moves
from .nesting import nested_agent_writer
from .user_surface import attached_displays, compose_user_activity, compose_user_surface

_log = logging.getLogger(__name__)
_PEER_TIMEOUT_S = 5.0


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
            user_home_dir=process.user_home,
        )
        delivery = AgentMessageDelivery(writes) if peer is None else peer.delivery
        watch = ConversationStreams()
        image_cache = MarkdownImageCache()
        shells = HostShells(writes, home, process.clock.now, token_factory=process.read_nonce)
        lifecycle = LifecycleAccess(shells=shells)
        sdk = await _start_sdk(serving, process, writes, home, delivery)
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
            workspaces=local.registry.workspaces,
            image_cache=image_cache,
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
                image_cache,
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
        on_change=writes.changes.mark_schedule_runtime,
    )
    workers.release_schedules = engine.release
    workers.reload_schedules = engine.reload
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
    image_cache: MarkdownImageCache,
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
        displays, liveness_link, shown_labels = (
            attached_displays(birth_displays(registry.agents), clients),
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
        engine = _schedule_engine(process, registry, writes, workers, delivery, sdk)
        user_activity = compose_user_activity(
            writes=writes,
            provider_roster=provider_roster,
            fleet=fleet,
            delivery_service=delivery_service,
            clients=clients,
            process=process,
            registry=registry,
            harness=harness,
            worker_identities=worker_identities,
            shells=shells,
            shown_labels=shown_labels,
            displays=displays,
            schedule_runtime=engine.runtime_state,
        )
        peer, agent_calls = register_agent_calls(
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
        cluster_token = (
            process.local_token
            if process.local_token is not None
            else (None if peer is None else peer.bearer_token)
        )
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
            memory_semantic=semantic_memory(config.memory_search_uri, cluster_token=cluster_token),
            memory_cluster_token=cluster_token,
            attached_status=clients.status,
            read_liveness=liveness_link,
            send_schedule_message=HostScheduleSink(delivery, asyncio.get_running_loop()).from_node,
            lifecycle=lifecycle,
            workspaces=registry.workspaces,
            chrome_socket=chrome_mcp_socket(process.homes.meiva_home, FIXED_PORTS["browser"])
            if config.has_shared_browser
            else None,
            computer_socket=computer_mcp_socket(process.homes.meiva_home)
            if config.has_computer_service
            else None,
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

        sched_service = build_schedule_service(
            writes,
            config.node,
            engine,
            process.clock.now,
            agents=lambda: tuple(provider_roster),
            agent_alias=fleet.alias,
        )
        sched_service, sched_peer = _schedule_routes(sched_service, peer)
        fleet_activity_peer = _fleet_activity_peer(
            config.node,
            writes,
            registry.database,
            fleet,
            mcp_bridge.labels.birth,
            process.clock.now,
            peer,
        )
        mcp_bridge.user.fleet_activity = fleet_activity_peer.query_json
        surface = compose_user_surface(
            listeners=listeners,
            writes=writes,
            process=process,
            registry=registry,
            delivery_service=delivery_service,
            delivery=delivery,
            provider_roster=provider_roster,
            active=active,
            user=user,
            harness=harness,
            fleet=fleet,
            clients=clients,
            usage=usage,
            watch=watch,
            image_cache=image_cache,
            quiesce=quiesce,
            peer=peer,
            displays=displays,
            birth_label=mcp_bridge.labels.birth,
            resolve_alias=mcp_bridge.resolve_alias,
            sender_lookup=sender_lookup,
            alias_wanted=alias_sync.wake,
            nest=nested_agent_writer(registry, writes, inherited, delivery_service.notify_timeline),
            user_fork=_user_fork,
            user_access=mcp_bridge.user,
            user_activity=user_activity,
            liveness_link=liveness_link,
            lifecycle=lifecycle,
            sched_service=sched_service,
            live_status=live_status,
            create_agent_service=create_agent_service,
        )
        moves = await compose_moves(
            workers, registry, shells, mcp_bridge.resolve_alias, peer, fleet
        )
        roster_streams = await compose_roster_streams(
            listeners,
            tuple(active),
            surface.local_api,
            surface.relay,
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
                routes=surface.extra_routes,
                stop=stop,
                mcp_router=mcp_router,
                local_mcp_router=local_mcp_router,
                clock=process.clock,
                open_conversation=(surface.conversation or surface.local_conversation).open,
                open_roster=roster_streams.open,
                open_file=surface.files.open,
            ),
        )
        if peer is not None:
            start_desktop_peer(
                side, peer, home, stop, euid=process.euid, caller_lookup=sender_lookup
            )
        if peer is not None and surface.conversation is not None:
            start_peer_listener(
                side,
                peer,
                home,
                process,
                stop,
                surface.relay,
                (
                    *sched_peer,
                    PeerRoute(*fleet_activity_peer.route_spec()),
                    ancestor_peer,
                    _activity_route(writes, usage, delivery_service),
                    alias_sync.route(),
                    *create_agent_peers,
                    surface.conversation.route(),
                    roster_streams.route(),
                    surface.files.route(),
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
            extra_routes={**surface.extra_routes, **moves.local_route()},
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


def _fleet_activity_peer(
    host: str,
    writes: HostLocalWrites,
    host_db_path: Path,
    fleet: FleetAliasStore,
    birth_label: Callable[[UUID], str | None],
    clock: Callable[[], datetime],
    peer: PeerWorker | None,
) -> FleetActivityPeer:
    endpoints: frozenset[str] = frozenset() if peer is None else frozenset(peer.endpoints or {})
    local_reader = build_local_fleet_activity_reader(
        host,
        writes.node.agent_state_dir,
        host_db_path=host_db_path,
        clock=clock,
        alias_for=fleet.alias,
        birth_label=birth_label,
        timeout_s=writes.node.timeout_s,
    )
    return FleetActivityPeer(
        node=host,
        endpoints=endpoints,
        exchange=None if peer is None else peer.exchange,
        read_local=local_reader,
        clock=clock,
    )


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
