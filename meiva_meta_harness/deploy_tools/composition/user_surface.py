"""Composition wiring for the Host's operator-facing API, relay, notifications, and streams."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from functools import partial
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.daemon.health import RouteHandler
from base.lm.harness.session import BackgroundItem
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites, SenderLookup
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.lifecycle_capability import (
    LifecycleAccess,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.capability import (
    UserAccess,
    UserLabels,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    JSONAnswer,
    UserFork,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    FleetAliasStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.mcp_subscriptions import (
    read_last_contact,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import (
    AgentLivenessLink,
    HostLocalAPI,
    build_local_api,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.activity import (
    HostUsageServices,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.auto_label.service import (
    AutoLabelService,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.file_routes import (
    LocalFileStreams,
    LocalFileWatch,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.host_shells import (
    HostShells,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.questions import (
    HostQuestions,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeHarnesses,
    runtime_route,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.steps import HostSteps
from meiva_meta_harness.agent_host.invocation.host_runtime.notifications.snapshot import (
    HostNotifications,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.quiesce import QuiesceGate, quiesce_route
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.routes import (
    HostCommands,
    LocalRoutes,
    local_user_routes,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.create_agent import (
    HostCreateAgentService,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_process import HostProcess
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.local_boot import PreparedClients
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    birth_fork_sources,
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
    HostSchedulesService,
    ScheduleRuntimeState,
)
from meiva_meta_harness.browser_http.notification_wire import NotificationSnapshot
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal
from meiva_meta_harness.domain.to_user.markdown_images import MarkdownImageCache
from meiva_meta_harness.fleet.activity import pull_activity
from meiva_meta_harness.fleet.runtime import PeerWorker
from meiva_meta_harness.fleet.user.conversation import ConversationEndpoint
from meiva_meta_harness.fleet.user.file_stream import FileEndpoint
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.host.net.peer_exchange import HOST_QUIESCE_PATH


@dataclass(slots=True)
class NotificationRelayLink:
    """Deferred link populated once the `UserRelay` is constructed."""

    relay: UserRelay | None = None

    async def read(self) -> tuple[tuple[NotificationSnapshot, ...], tuple[str, ...]]:
        relay = self.relay
        return ((), ()) if relay is None else await relay.peer_notifications()


@dataclass(frozen=True, slots=True)
class UserSurface:
    """Composed local user API, cross-host relay, streaming endpoints, and HTTP routes."""

    relay: UserRelay | None
    local_api: HostLocalAPI
    local_conversation: LocalConversation
    conversation: ConversationEndpoint | None
    files: FileEndpoint
    extra_routes: dict[tuple[str, str], RouteHandler]


def attached_displays(
    base_displays: Callable[[UUID], bool],
    clients: PreparedClients,
) -> Callable[[UUID], bool]:
    def displays(agent: UUID) -> bool:
        return base_displays(agent) and (
            agent not in clients.signals.bridge_agents
            or clients.identity.active_binding(agent) is not None
        )

    return displays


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


def compose_user_activity(
    *,
    writes: HostLocalWrites,
    provider_roster: dict[UUID, Harness],
    fleet: FleetAliasStore,
    delivery_service: DeliveryService,
    clients: PreparedClients,
    process: HostProcess,
    registry: HostRegistry,
    harness: RuntimeHarnesses,
    worker_identities: Mapping[UUID, WorkerIdentity],
    shells: HostShells,
    shown_labels: Callable[[UUID], str | None],
    displays: Callable[[UUID], bool],
    schedule_runtime: Callable[[UUID], ScheduleRuntimeState] | None = None,
) -> UserActivity:
    """Build the read model for user-facing activity snapshots on this Host."""
    schedule_work = _combined_schedule_work(
        delivery_service, clients, lambda: process.clock.now().timestamp()
    )
    return UserActivity(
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
        schedule_runtime=schedule_runtime,
    )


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
) -> tuple[HostNotifications, NotificationRelayLink]:
    link = NotificationRelayLink()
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


def _user_relay(
    local_api: HostLocalAPI,
    peer: PeerWorker | None,
    notifications: NotificationRelayLink,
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


def _relay_conversation(
    op_relay: UserRelay | None, local_conversation: LocalConversation
) -> ConversationEndpoint | None:
    return None if op_relay is None else ConversationEndpoint(op_relay, local_conversation)


def compose_user_surface(
    *,
    listeners: AsyncExitStack,
    writes: HostLocalWrites,
    process: HostProcess,
    registry: HostRegistry,
    delivery_service: DeliveryService,
    delivery: AgentMessageDelivery,
    provider_roster: dict[UUID, Harness],
    active: set[UUID],
    user: OriginPrincipal,
    harness: RuntimeHarnesses,
    fleet: FleetAliasStore,
    clients: PreparedClients,
    usage: HostUsageServices,
    watch: ConversationStreams,
    image_cache: MarkdownImageCache | None = None,
    quiesce: QuiesceGate,
    peer: PeerWorker | None,
    displays: Callable[[UUID], bool],
    birth_label: Callable[[UUID], str | None],
    resolve_alias: Callable[[int], Awaitable[UUID | None]],
    sender_lookup: SenderLookup,
    alias_wanted: Callable[[], None],
    nest: Callable[[UUID, UUID | None], Awaitable[None]],
    user_fork: Callable[[UserFork], Awaitable[JSONAnswer]],
    user_access: UserAccess,
    user_activity: UserActivity,
    liveness_link: AgentLivenessLink,
    lifecycle: LifecycleAccess,
    sched_service: HostSchedulesService,
    live_status: HostStatusService,
    create_agent_service: HostCreateAgentService,
) -> UserSurface:
    """Wire local routes, relay, notifications, user access, and conversation/file streams."""
    notifications, notifications_link = _host_notifications(
        writes,
        provider_roster,
        displays,
        birth_label,
        fleet.alias,
        harness.projection,
        process.clock.monotonic,
    )
    shared_image_cache = image_cache if image_cache is not None else MarkdownImageCache()
    local_routes = LocalRoutes(
        writes,
        delivery_service,
        provider_roster,
        user,
        alias_for=fleet.alias,
        projection=harness.projection,
        numbered_agent=fleet.agent,
        lookup_alias=resolve_alias,
        sender_lookup=sender_lookup,
        watch=watch,
        workspaces=registry.workspaces,
        linked_files=process.linked_files,
        image_cache=shared_image_cache,
        questions=HostQuestions(writes, process.clock.now),
        steps=HostSteps(writes, process.clock.now),
        models=registry.view(harness.live_model),
        waiting=harness.waiting,
        usage_activity=usage.query_activity,
        on_user_send=usage.activity.attention.record_user_send,
        commands=HostCommands(home=process.homes.meiva_home),
        labels=UserLabels(birth_label),
        nest=nest,
        fork=user_fork,
        birth_displays=displays,
        runtime=runtime_route(harness, provider_roster),
        read_attached_in_conn=clients.status.read_in_conn,
        user_access=user_access,
        attention_focus=usage.activity.attention.record_focus,
        notifications=notifications,
        alias_wanted=alias_wanted,
        auto_label=_auto_label_service(listeners, writes, registry, birth_label, process, watch),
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
    _wire_user_access(
        user_access,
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
    local_conversation = LocalConversation(
        writes,
        watch,
        local_routes.agent_by_alias,
        local_routes.read_run,
        LocalFileWatch(registry.workspaces, process.linked_files).follow,
        workspaces=registry.workspaces,
        linked_files=process.linked_files,
        image_cache=shared_image_cache,
    )
    conversation = _relay_conversation(op_relay, local_conversation)
    files = FileEndpoint(
        LocalFileStreams(writes, registry.workspaces, process.linked_files),
        local_routes.agent_by_alias,
        op_relay,
    )
    return UserSurface(
        relay=op_relay,
        local_api=local_api,
        local_conversation=local_conversation,
        conversation=conversation,
        files=files,
        extra_routes=extra_routes,
    )
