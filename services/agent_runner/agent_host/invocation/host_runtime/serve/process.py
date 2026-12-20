import asyncio
import logging
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.agents.inbox.host_write import NotCurrentHostError, OriginPrincipal
from base.agents.incarnation.host_sdk import RESTART_REQUEST_LIMIT
from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import StepsUpdated, TimelineHead
from base.api_contracts.notification import NotificationSnapshot
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.daemon.health import RouteHandler, start_health_server, stop_health_server
from base.daemon.schedules.builtin_schedules import BuiltinSchedule
from base.paths import memory_dir, repo_root
from services.agent_runner.agent_host.lifecycle.instance import HeldInstanceLock
from services.agent_runner.browser_http.server import (
    maybe_start_browser_server,
)
from services.agent_runner.external_mcp import EventHub

from ...agent_message_delivery import AgentMessageDelivery
from ...external.harness_skills import HarnessSkills
from ...external.host_projection_reads import ProjectionReader
from ...external.host_residents import CliTurnObserver
from ...host_local import HostLocalBoot, HostLocalWrites, SenderLookup
from ...host_schedules import HostScheduleEngine, HostSchedulesService
from ...provider.host_turn import HostHarnessConfig
from ...provider.usage_record import HostUsageRow
from ..birth import ManagedBirthService, ManagedBirthState, fresh_agent, prepare_managed_birth
from ..capabilities.lifecycle_capability import LifecycleAccess
from ..capabilities.memory import API_KEY_ENV, semantic_memory
from ..capabilities.peer import HostDeliverFn
from ..capabilities.schedule_engine import (
    HostScheduleDatabases,
    HostScheduleSink,
    build_schedule_service,
    reconcile_builtins_at_start,
    release_builtins,
    run_schedule_engine,
    script_launch,
)
from ..capabilities.user.capability import UserAccess, UserLabels
from ..capabilities.user.contracts import RUNTIME_CONFIGURE_PATH
from ..config import AgentConfig, HostConfig
from ..interactions.activity import (
    HostBalanceHandles,
    HostUsageServices,
    prepare_host_balances,
    prepare_usage_services,
    run_initial_usage_sync,
)
from ..interactions.external_mcp_bridge import HostExternalMcpBridge, build_external_mcp_router
from ..interactions.host_shells import HostShells
from ..interactions.mcp_ops.attached_inbox import AttachedInbox
from ..interactions.mcp_ops.attached_status import AgyProviderStatus, AttachedRunStatusReader
from ..interactions.questions import HostQuestions
from ..interactions.runtime_overrides import (
    RuntimeHarnesses,
    RuntimeStore,
    open_runtime_harnesses,
    runtime_route,
)
from ..interactions.steps import HostSteps
from ..interactions.timeline_turn import timeline_sender_lookup
from ..notifications.snapshot import HostNotifications
from ..peer.agent_calls import AgentPeerCalls
from ..peer.agent_label import agent_alias, birth_displays
from ..peer.host_status import HostStatusService, host_status
from ..peer.listener import PeerRoute
from ..peer.live_chat import LiveChatWatch
from ..peer.peer_worker import PeerWorker, serve_peer_worker, start_peer_worker
from ..peer.queue_workers import QueueWake, sweep_queues
from ..peer.user_activity import UserActivity
from ..peer.user_relay import UserRelay, configure_user_peers
from ..peer.user_roster import UserWorkersPeer
from ..provider_settings import (
    InputSettings,
    default_provider_home,
    harness_config,
    initial_known_principals,
)
from ..provision import ProvisionedHost, provision
from ..quiesce import HOST_QUIESCE_PATH, QuiesceGate, quiesce_route
from ..registry.host_registry import HostRegistry
from ..routes import HostCommands, LocalRoutes, local_user_routes, user_worker_identities
from ..sdk.host_sdk import HostSDKServer
from ..sdk.host_sdk_socket import host_sdk_socket_path, serve_host_sdk
from .birth_workers import BirthWorkers, start_birth_service
from .delivery import DeliveryService
from .delivery_build import host_delivery
from .host_process import HostProcess
from .quota import bind_quota_fallback
from .standing_context import standing_context

_log = logging.getLogger(__name__)
_SQLITE_TIMEOUT_S = 5.0
_PEER_TIMEOUT_S = 5.0
_PEERS = ("agent:", "machine-schedule:")


async def _warm_rosters(routes: LocalRoutes, relay: UserRelay) -> None:
    """Read every local roster row once in the background, so the first roster after a start
    answers from the cache instead of opening thousands of agent databases in the request."""
    try:
        _ = await routes.read_roster()
        await relay.warm()
    except (NotCurrentHostError, OSError, SQLiteError, ValueError) as error:
        _log.warning("Roster warm-up stopped: %s", type(error).__name__)


@dataclass(slots=True)
class _NotificationRelayLink:
    relay: UserRelay | None = None

    async def read(self) -> tuple[NotificationSnapshot, ...]:
        relay = self.relay
        return () if relay is None else (await relay.peer_notifications()).snapshots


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


def _steps_publisher(watch: LiveChatWatch | None) -> Callable[[UUID], None] | None:
    if watch is None:
        return None
    loop = asyncio.get_running_loop()

    def publish(agent: UUID) -> None:
        _ = loop.call_soon_threadsafe(watch.publish, agent, StepsUpdated())

    return publish


def _prepare_meiva_harness_fallback(
    process: HostProcess, runtime: RuntimeStore, agent: UUID
) -> None:
    fallback = process.meiva_harness_fallbacks
    try:
        ready = fallback is not None and fallback.prepare(
            runtime.effective(agent, runtime.pin(agent))
        )
    except (OSError, ValueError):
        ready = False
    if not ready:
        _log.warning("Configured Meiva fallback is unavailable for agent %s", agent)


async def _provision_harnesses(
    process: HostProcess,
    writes: HostLocalWrites,
    runtime: RuntimeStore,
    resume_config: HostConfig,
    balances: HostBalanceHandles,
    home: Path,
) -> tuple[
    ProvisionedHost, dict[UUID, HostHarnessConfig], Callable[[AgentConfig], HostHarnessConfig]
]:
    config = process.config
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
        parent_environ=process.parent_environ,
        user_home=process.user_home,
        meiva_home=process.homes.meiva_home,
        clock=process.clock.now,
        on_persist_balance=balances.persist_balance,
        prepare_home=skills.prepare,
        input_settings=await asyncio.to_thread(
            InputSettings.load, process.homes.meiva_home, process.credentials
        ),
    )
    harness_configs: dict[UUID, HostHarnessConfig] = {}

    def prepare_agent(entry: AgentConfig) -> None:
        pin = runtime.pin(entry.agent)
        effective = runtime.effective(entry.agent, pin)
        if effective.meiva_harness is None:
            harness_configs[entry.agent] = make_settings(effective)
        elif pin is not None:
            _prepare_meiva_harness_fallback(process, runtime, entry.agent)

    provisioned = await asyncio.to_thread(
        provision,
        writes,
        resume_config,
        home=home,
        user_home=process.user_home,
        prepare_agent=prepare_agent,
    )
    return provisioned, harness_configs, make_settings


def _live_extra_routes(
    local_routes: LocalRoutes,
    delivery: AgentMessageDelivery | None,
    relay: UserRelay | None,
    quiesce: QuiesceGate,
    delivery_service: DeliveryService,
) -> dict[tuple[str, str], RouteHandler]:
    return {
        **local_user_routes(local_routes, delivery, relay),
        ("POST", HOST_QUIESCE_PATH): quiesce_route(quiesce, lambda: delivery_service.running_count),
    }


def _wire_user_access(
    user_access: UserAccess,
    sched_service: HostSchedulesService,
    live_status: HostStatusService,
    usage: HostUsageServices,
    delivery_service: DeliveryService,
) -> None:
    user_access.host_schedules = sched_service
    user_access.status = live_status.read
    user_access.balances = live_status.read_balances
    user_access.usage = lambda request: usage.activity.read(request, delivery_service.running_count)


async def serve_host(instance: HeldInstanceLock, process: HostProcess, stop: asyncio.Event) -> None:
    """Serve until `stop`."""
    home = instance.home
    managed = await asyncio.to_thread(
        prepare_managed_birth,
        process.config,
        registry=HostRegistry(home, darwin=process.darwin, now=process.clock.now),
        meiva_home=process.homes.meiva_home,
    )
    if managed is not None:
        process = replace(process, config=managed.config)
    config = process.config
    active: set[UUID] = set()
    attached: set[UUID] = set()
    loop = asyncio.get_running_loop()
    inbox, outbox = QueueWake(loop), QueueWake(loop)
    mint_secret = process.read_nonce or (lambda: str(fresh_agent(process.clock)))
    mcp_hub = EventHub(
        clock=process.clock.now,
        mint_secret=mint_secret,
        allow_fake_ip_webhooks=config.external_mcp_allow_fake_ip_webhooks,
    )
    user = OriginPrincipal(f"user:{config.cluster}")
    known = initial_known_principals(config, user)

    def admit(principal: OriginPrincipal, agent: UUID) -> bool:
        # Any Agent, external identity or machine schedule of a cluster member may reach an
        # Agent hosted here; the peer route has already checked the cluster token and that the
        # sender is a known cluster host.
        return agent in active and (principal in known or principal.value.startswith(_PEERS))

    known_hosts = frozenset({config.node, *(() if config.peer is None else config.peer.endpoints)})
    boot = HostLocalBoot(
        config.cluster,
        known_hosts,
        _SQLITE_TIMEOUT_S,
        admit,
        inbox,
        lambda _: {},
    )

    def hint_client(agent: UUID) -> None:
        attached_inbox.hint(agent, loop)

    def notify_delivery(agent: UUID, inbox_id: int) -> None:
        attached_inbox.notify_delivery(agent, inbox_id)

    writes = replace(
        boot.open_writer(instance, local_node=config.node, darwin=process.darwin),
        hint_client=hint_client,
        notify_delivery=notify_delivery,
    )
    attached_status = _attached_run_status(process, writes)
    attached_inbox = AttachedInbox(writes, attached, mcp_hub, attached_status)
    runtime = RuntimeStore(writes, config, meiva_database=process.meiva_database)
    resume_config = await asyncio.to_thread(runtime.load)
    balances = await asyncio.to_thread(
        prepare_host_balances,
        home,
        config.node,
        process.euid,
        process.clock.now(),
        darwin=process.darwin,
    )
    provisioned, harness_configs, make_settings = await _provision_harnesses(
        process,
        writes,
        runtime,
        resume_config,
        balances,
        home,
    )
    active.update(provisioned.local_agents)
    attached.update(provisioned.attached_agents)
    client_owned = attached | provisioned.record_free_agents
    async with AsyncExitStack() as serving:
        peer = await start_peer_worker(
            serving,
            config.peer,
            writes,
            home,
            wake_outbox=outbox.wake,
            timeout_s=_PEER_TIMEOUT_S,
            clock=process.clock.now,
        )
        delivery = (
            peer.delivery
            if peer is not None
            else None
            if managed is None and not client_owned
            else AgentMessageDelivery(writes, outbox.wake)
        )
        nonce = process.read_nonce
        watch = LiveChatWatch(active, nonce()[:32]) if nonce is not None else None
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
        harness = await open_runtime_harnesses(
            runtime,
            harness_configs,
            make_settings,
            process.clock,
            sdk.tools if config.enable_sdk else None,
            serving,
        )
        if process.meiva_harness_fallbacks is not None:
            harness.prepare_meiva_harness = process.meiva_harness_fallbacks.prepare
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
        delivery_service, provider_roster, quiesce, recover_startup = host_delivery(
            writes, process, home, active - client_owned, harness, sdk, watch, usage
        )
        harness.cli_turn_observers.append(_cli_turn_observer(usage, watch))
        provider_roster.update(dict.fromkeys(attached, Harness.ANTIGRAVITY))
        provider_roster.update(
            {
                entry.agent: entry.harness
                for entry in config.agents
                if entry.agent in provisioned.record_free_agents
            }
        )
        for agent in active - client_owned:
            await recover_startup(agent)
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
            user,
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
            attached_inbox,
            attached_status,
        )


def _bind_external_services(
    sdk: HostSDKServer,
    harness: RuntimeHarnesses,
    bridge: HostExternalMcpBridge,
    shared_memory: Path,
) -> None:
    sdk.register_external_bridge(bridge)
    harness.standing_context = standing_context(harness.store.entries, bridge, shared_memory)


def _bind_client_services(
    inbox: AttachedInbox,
    provisioned: ProvisionedHost,
    bridge: HostExternalMcpBridge,
    sender_lookup: SenderLookup,
    watch: LiveChatWatch | None,
) -> None:
    inbox.sender_lookup = sender_lookup
    inbox.record_free_agents = provisioned.record_free_agents
    inbox.record_free_delivery = bridge.inbox_committed
    if watch is not None:
        inbox.notify = bridge.notify = lambda agent: watch.publish(agent, TimelineHead())


def _peer_host_deliver(peer: PeerWorker | None) -> HostDeliverFn | None:
    if peer is None or peer.host_deliver is None:
        return None
    return peer.host_deliver.deliver


def _attached_run_status(process: HostProcess, writes: HostLocalWrites) -> AttachedRunStatusReader:
    return AttachedRunStatusReader(
        writes,
        AgyProviderStatus(home_dir=process.user_home, environ=process.environ),
    )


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
    watch: LiveChatWatch | None,
    shells: HostShells,
    lifecycle: LifecycleAccess,
    usage: HostUsageServices,
    attached_inbox: AttachedInbox,
    attached_status: AttachedRunStatusReader,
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
            peer,
            harness,
            delivery_service,
            provider_roster,
            usage.births,
            worker_identities,
        )
        birth_service = await start_birth_service(managed, sdk, provisioned, workers)
        peer, agent_calls = _register_agent_calls(
            process,
            writes,
            delivery_service,
            delivery,
            sdk,
            peer,
            projection=harness.projection,
            birth_service=birth_service,
            attached_status=attached_status,
        )
        live_status = host_status(
            config,
            home,
            process.euid,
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
            delivery_service,
            inbox,
            provider_roster,
            worker_identities,
            live_status,
            lifecycle,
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
            gateway_token_digest=(
                process.browser.token_digest if process.browser else process.local_token_digest
            ),
            clock=process.clock.now,
            allocate_uuid=partial(fresh_agent, process.clock),
            mint_secret=attached_inbox.hub.mint_secret or (lambda: str(fresh_agent(process.clock))),
            hub=attached_inbox.hub,
            client_inbox=attached_inbox,
            writes=writes,
            provider_roster=provider_roster,
            aliases=provisioned.aliases,
            delivery=delivery_service,
            schedule_engine=engine,
            default_timezone=(
                process.system_timezone if isinstance(process.system_timezone, str) else None
            ),
            birth_service=birth_service,
            projection=harness.projection,
            loop=asyncio.get_running_loop(),
            issuer_url=config.external_mcp_issuer_url,
            allow_fake_ip_webhooks=config.external_mcp_allow_fake_ip_webhooks,
            host_deliver=_peer_host_deliver(peer),
            agent_calls=agent_calls,
            peer_status=live_status.peer,
            managed_births=usage.births,
            configured_agents=config.agents,
            available_harnesses=config.available_harnesses(),
            memory_root=memory_dir(home=process.homes.meiva_home),
            memory_search_uri=config.memory_search_uri,
            memory_semantic=semantic_memory(
                config.memory_search_uri,
                locator=process.embedding_locator,
                api_key=process.credentials.get(API_KEY_ENV),
            ),
            attached_status=attached_status,
            send_schedule_message=HostScheduleSink(writes, delivery).from_node,
            steps_notify=_steps_publisher(watch),
            lifecycle=lifecycle,
        )
        await asyncio.to_thread(mcp_bridge.seed_sync_state)
        _bind_external_services(sdk, harness, mcp_bridge, memory_dir(home=process.homes.meiva_home))
        sdk.bind_schedules(engine)
        sender_lookup = harness.sender_lookup = timeline_sender_lookup(
            mcp_bridge.labels,
            usage.births,
            provisioned.aliases,
            birth_service,
        )
        _bind_client_services(attached_inbox, provisioned, mcp_bridge, sender_lookup, watch)
        _ = tasks.create_task(attached_inbox.watch_records(stop))
        displays = birth_displays(config.agents, usage.births)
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
            workspaces={entry.agent: entry.workspace for entry in config.agents},
            linked_files=process.linked_files,
            questions=HostQuestions(writes, process.clock.now),
            steps=HostSteps(writes, process.clock.now, _steps_publisher(watch)),
            models=harness.models,
            usage_activity=usage.query_activity,
            on_user_send=usage.observe_user_send,
            commands=HostCommands(home=process.homes.meiva_home, environ=process.environ),
            labels=UserLabels(
                mcp_bridge.labels.birth, lambda agent: mcp_bridge.seed_sync_state((agent,))
            ),
            birth_displays=displays,
            runtime=runtime_route(harness, provider_roster, worker_identities),
            attached_run_status=attached_status.read_current,
            user_access=mcp_bridge.user,
            attention_focus=usage.activity.record_focus,
            notifications=notifications,
        )
        user_activity = UserActivity(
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
            context_usage=harness.initial.context_usage_store.get,
            running_inbox=delivery_service.running_inbox,
        )
        op_workers, op_relay = await configure_user_peers(
            config,
            writes,
            lambda: tuple(active),
            local_routes.apply_user,
            user_activity,
            exchange=None if peer is None else peer.exchange,
            directory=None if peer is None else peer.directory,
            now=process.clock.now,
            agent_rows=local_routes.read_agent_rows,
            local_notifications=notifications.local_snapshot,
        )
        notifications_link.relay = op_relay
        lifecycle.timeline = local_routes.read_self_timeline

        sched_service, sched_peer = build_schedule_service(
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
        _wire_user_access(mcp_bridge.user, sched_service, live_status, usage, delivery_service)
        extra_routes = _live_extra_routes(
            local_routes, delivery, op_relay, quiesce, delivery_service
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
        browser = process.browser
        browser_cfg = browser and replace(
            browser, extra_routers=(*browser.extra_routers, mcp_router), updating=quiesce.updating
        )
        await maybe_start_browser_server(
            tasks, listeners, browser_cfg, extra_routes, clock=process.clock
        )
        _log.info("Agent Host ready on 127.0.0.1:%s", config.port)
        workers.start_active(provisioned.attached_agents | provisioned.record_free_agents)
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
        quiesce.shutdown(delivery_service.cancel_for_shutdown)
        await listeners.aclose()
        inbox.stop()
        outbox.stop()


def _start_peer_tasks(
    tasks: asyncio.TaskGroup,
    peer: PeerWorker | None,
    home: Path,
    process: HostProcess,
    stop: asyncio.Event,
    user: UserRelay | None,
    workers: UserWorkersPeer | None,
    mcp_bridge: HostExternalMcpBridge,
    schedule_peer_routes: tuple[PeerRoute, ...],
) -> None:
    if peer is None:
        return
    poll_s = process.config.poll_s
    ctx = process.config, process.config_path, process.user_home, process.euid
    peer_extra_routes = (mcp_bridge.sync_route(), *schedule_peer_routes)
    _ = tasks.create_task(
        serve_peer_worker(
            peer,
            home,
            process.image,
            stop,
            poll_s=poll_s,
            user=user,
            workers=workers,
            clock=process.clock.now,
            extra_routes=peer_extra_routes,
            deploy_context=ctx,
            supervisor=process.supervisor,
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
    attached_status: AttachedRunStatusReader,
) -> tuple[PeerWorker | None, AgentPeerCalls | None]:
    if sdk is None or not process.config.enable_sdk or process.read_nonce is None:
        return peer, None

    def on_remote_child(agent: UUID, alias: int) -> None:
        if birth_service is not None:
            birth_service.record_remote_alias(agent, alias)

    agent_calls = AgentPeerCalls(
        writes,
        turns,
        process.read_nonce,
        delivery,
        projection=projection,
        exchange=None if peer is None else peer.exchange,
        remote_birth=None if birth_service is None else birth_service.create_remote_child,
        external_birth=None if birth_service is None else birth_service.create_external_child,
        on_remote_child=on_remote_child,
        read_attached_status=attached_status.read_if_attached,
    )
    return (None if peer is None else replace(peer, agent_calls=agent_calls)), agent_calls
