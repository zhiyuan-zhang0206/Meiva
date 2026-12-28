# meiva:note
# The external `/mcp` bridge: builds the host capability service over the `PeerAccess` port and
# mounts the shared operation rows. Peer operations reach the service, not bridge methods.
# meiva:link meiva_meta_harness/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from fastapi import APIRouter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.host.self_capability import INBOX_MESSAGE_EVENT_TYPE
from base.api_contracts.identity import try_parse_agent_alias
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_price_book
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.peer import (
    PeerDelivery,
    PeerForkAgent,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_calls import (
    ReadLiveness,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    ReadPeerDirectory,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    ShownLabels,
    birth_displays,
    birth_labels,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.turn_calls import (
    TurnCancelPort,
)
from meiva_meta_harness.agent_host.invocation.host_schedules import HostScheduleEngine
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.invocation.settlement.model_calls import RecordedCallBooks
from meiva_meta_harness.browser_http.external_mcp import (
    AuthConfig,
    EventHub,
    McpAuthService,
    McpService,
    create_external_mcp_router,
)
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError

from ..birth import ManagedBirthService
from ..capabilities.bindings import mcp_tools
from ..capabilities.callers import CapabilityRouting
from ..capabilities.lifecycle_capability import LifecycleAccess
from ..capabilities.memory import SemanticMemory
from ..capabilities.peer import PeerAccess, PeerCalls, PeerStatusReader, peer_row
from ..capabilities.self_capability import SelfAccess
from ..capabilities.service import HostCapabilityService, MemoryAccess, UnknownAgentError
from ..capabilities.user.capability import UserAccess
from ..config import AgentConfig
from ..host_db import (
    host_db_connection,
)
from ..host_db.bridge_identity import BridgeIdentityStore
from ..host_db.fleet_aliases import FleetAliasStore
from ..host_db.mcp_subscriptions import read_last_contact
from .bridge_daemon.service import HostBridgeProtocol
from .mcp_ops.attached_status import AttachedRunStatusReader
from .mcp_ops.bridge_routes import bridge_credentials, bridge_routes, session_claims
from .mcp_ops.client_inbox import ClientInbox
from .mcp_ops.desktop_tools import DesktopTools
from .mcp_ops.external_host_state import HostScheduleSubscriptionMixin
from .mcp_ops.external_oauth import HostOAuthMixin
from .questions import HostQuestions
from .steps import HostSteps


@dataclass(slots=True)
class HostExternalMcpBridge(HostOAuthMixin, HostScheduleSubscriptionMixin):
    host_db_path: Path
    local_node: str
    darwin: bool
    clock: Callable[[], datetime]
    allocate_uuid: Callable[[], UUID]
    hub: EventHub
    writes: HostLocalWrites
    provider_roster: Mapping[UUID, Harness]
    entries: Mapping[UUID, AgentConfig]
    fleet: FleetAliasStore
    delivery: TurnCancelPort
    schedule_engine: HostScheduleEngine
    default_timezone: str | None
    attached_run_status: AttachedRunStatusReader
    bridge_identity: BridgeIdentityStore | None = None
    birth_service: ManagedBirthService | None = None
    projection: ProjectionReader | None = None
    loop: asyncio.AbstractEventLoop | None = None
    agent_calls: PeerCalls | None = None
    message_delivery: PeerDelivery | None = None
    peer_status: PeerStatusReader | None = None
    peer_directory: ReadPeerDirectory | None = None
    available_harnesses: tuple[str, ...] = ("meiva", "claude_code", "codex", "antigravity")
    memory_root: Path | None = None
    memory_search_uri: str | None = None
    memory_semantic: SemanticMemory | None = None
    memory_cluster_token: str | None = field(default=None, repr=False)
    send_schedule_message: Callable[[UUID, str, str], None] | None = None
    notify: Callable[[UUID], None] | None = None
    lifecycle: LifecycleAccess = field(default_factory=LifecycleAccess)
    user: UserAccess = field(default_factory=UserAccess)
    read_liveness: ReadLiveness | None = None
    claim_alias: Callable[[UUID], Awaitable[int]] | None = None
    fork_agent: PeerForkAgent | None = None
    capabilities: HostCapabilityService = field(init=False)
    labels: ShownLabels = field(init=False)

    def __post_init__(self) -> None:
        self.labels = ShownLabels(
            self.writes, birth_labels(self.entries), birth_displays(self.entries)
        )
        peer = PeerAccess(
            writes=self.writes,
            turns=self.delivery,
            latest_reply=self._latest_reply,
            births=self.birth_service,
            delivery=self.message_delivery,
            calls=self.agent_calls,
            read_running=self._read_cluster_turn_id,
            read_attached=self.attached_run_status.read_if_attached,
            read_liveness=self.read_liveness,
            last_contact=partial(read_last_contact, self.host_db_path),
            peer_status=self.peer_status,
            directory=self.peer_directory,
            available_harnesses=self.available_harnesses,
            allocate_uuid=self.allocate_uuid,
            fork_agent=self.fork_agent,
        )
        self_access = SelfAccess(
            writes=self.writes,
            inbox=self._mailbox(),
            questions=HostQuestions(self.writes, self.clock),
            steps=HostSteps(self.writes, self.clock),
            bridge_inbox=ClientInbox(self.writes, self._sender, Runner.BRIDGE),
            require_claimed=None
            if self.bridge_identity is None
            else self.bridge_identity.require_active,
            publish_reply=self._publish_agent_reply,
            notify=self._notify_snapshot,
            claim_alias=self.claim_alias,
        )
        self.capabilities = HostCapabilityService(
            open_db=self.open_db,
            clock=self.clock,
            now_iso=self.now_iso,
            local_node=self.local_node,
            engine=self.schedule_engine,
            default_timezone=self.default_timezone,
            routing=CapabilityRouting(self.resolve_target, self.fleet.alias),
            memory=MemoryAccess(
                self.memory_root,
                self.memory_search_uri,
                self.memory_semantic,
                cluster_token=self.memory_cluster_token,
            ),
            entries=self.entries,
            provider_roster=self.provider_roster,
            roster_facts=self.labels.facts,
            peer=peer,
            send_schedule_message=self.send_schedule_message,
            self_access=self_access,
            lifecycle=self.lifecycle,
            user=self.user,
        )

    async def _latest_reply(self, agent: UUID) -> str | None:
        if self.projection is None:
            raise RuntimeError("External MCP last message requires the Host projection reader")
        return await self.projection.read_latest_output(agent)

    def now_iso(self) -> str:
        return self.clock().astimezone(UTC).isoformat()

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]:
        return host_db_connection(self.host_db_path, read_only=read_only, darwin=self.darwin)

    def _notify_snapshot(self, agent: UUID) -> None:
        if self.notify is not None:
            self.notify(agent)

    async def _publish_agent_reply(self, agent_uuid: str, payload: dict[str, object]) -> None:
        targets = await asyncio.to_thread(self.list_targets_for, agent_uuid)
        _ = await self.hub.publish("agent_reply", agent_uuid, payload, targets)

    def _mailbox(self) -> ClientInbox:
        return ClientInbox(self.writes, self._sender, Runner.CLOUD)

    def _sender(self, agent: UUID) -> tuple[str | None, int | None]:
        row = peer_row(
            agent,
            local_agents=self.provider_roster,
            labels=self.labels.read,
            alias_for=self.fleet.alias,
        )
        return row.label, row.alias

    def resolve_target(self, target: int | str) -> UUID | None:
        """The Agent a number names on any Host, or the Agent a UUID names on this one."""
        if isinstance(target, str):
            with suppress(ValueError):
                return self._hosted_here(UUID(target))
        number = try_parse_agent_alias(target)
        return None if number is None else self.fleet.agent(number)

    def _hosted_here(self, agent: UUID) -> UUID | None:
        if agent in self.provider_roster:
            return agent
        return agent if self.writes.hosts(agent) else None

    async def resolve_alias(self, alias: int) -> UUID | None:
        try:
            return await self.capabilities.resolve_agent(alias)
        except UnknownAgentError:
            return None

    def _read_cluster_turn_id(self, agent: UUID) -> str | None:
        return self.delivery.running_turn_id(agent)

    async def caller_exists(self, agent_uuid: str) -> bool:
        return await asyncio.to_thread(self.resolve_target, agent_uuid) is not None

    async def has_mcp_inbox(self, agent_uuid: str) -> bool:
        return await self.capabilities.has_mcp_inbox(agent_uuid)

    def inbox_committed(self, agent: UUID, inbox_id: int) -> None:
        try:
            event = self._mailbox().event(
                agent,
                inbox_id,
                agent_alias=self.fleet.alias(agent),
                created_at_fallback=self.clock().astimezone(UTC).isoformat().replace("+00:00", "Z"),
            )
        except (NotCurrentHostError, PermissionError):
            return
        self._publish_event(
            INBOX_MESSAGE_EVENT_TYPE,
            str(agent),
            event.model_dump(mode="json"),
        )


def build_external_mcp_router(
    *,
    local_node: str,
    darwin: bool,
    gateway_token_digest: str,
    clock: Callable[[], datetime],
    allocate_uuid: Callable[[], UUID],
    mint_secret: Callable[[], str],
    writes: HostLocalWrites,
    provider_roster: Mapping[UUID, Harness],
    entries: Mapping[UUID, AgentConfig],
    fleet: FleetAliasStore,
    delivery: TurnCancelPort,
    schedule_engine: HostScheduleEngine,
    default_timezone: str | None,
    birth_service: ManagedBirthService | None = None,
    projection: ProjectionReader | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
    issuer_url: str | None = None,
    allow_fake_ip_webhooks: bool = False,
    agent_calls: PeerCalls | None = None,
    message_delivery: PeerDelivery | None = None,
    peer_status: PeerStatusReader | None = None,
    peer_directory: ReadPeerDirectory | None = None,
    available_harnesses: tuple[str, ...] = ("meiva", "claude_code", "codex", "antigravity"),
    memory_root: Path | None = None,
    memory_search_uri: str | None = None,
    memory_semantic: SemanticMemory | None = None,
    memory_cluster_token: str | None = None,
    send_schedule_message: Callable[[UUID, str, str], None] | None = None,
    hub: EventHub | None = None,
    bridge_identity: BridgeIdentityStore | None = None,
    bridge_prices: PriceBook | None = None,
    on_bridge_model: Callable[[UUID, str | None, str | None], bool] | None = None,
    attached_status: AttachedRunStatusReader,
    read_liveness: ReadLiveness | None = None,
    lifecycle: LifecycleAccess | None = None,
    user: UserAccess | None = None,
    workspaces: Mapping[UUID, Path] | None = None,
    claim_alias: Callable[[UUID], Awaitable[int]] | None = None,
    chrome_socket: Path | None = None,
    computer_socket: Path | None = None,
    fork_agent: PeerForkAgent | None = None,
) -> tuple[HostExternalMcpBridge, APIRouter, APIRouter]:
    """The bridge, the router other computers may reach, and the one only this computer may."""
    hub = hub or EventHub(
        clock=clock, allow_fake_ip_webhooks=allow_fake_ip_webhooks, mint_secret=mint_secret
    )
    bridge = HostExternalMcpBridge(
        host_db_path=writes.node.host_db,
        local_node=local_node,
        darwin=darwin,
        clock=clock,
        allocate_uuid=allocate_uuid,
        hub=hub,
        writes=writes,
        provider_roster=provider_roster,
        entries=entries,
        fleet=fleet,
        claim_alias=claim_alias,
        fork_agent=fork_agent,
        delivery=delivery,
        schedule_engine=schedule_engine,
        default_timezone=default_timezone,
        birth_service=birth_service,
        projection=projection,
        loop=loop,
        agent_calls=agent_calls,
        message_delivery=message_delivery,
        peer_status=peer_status,
        peer_directory=peer_directory,
        available_harnesses=available_harnesses,
        memory_root=memory_root,
        memory_search_uri=memory_search_uri,
        memory_semantic=memory_semantic,
        memory_cluster_token=memory_cluster_token,
        attached_run_status=attached_status,
        read_liveness=read_liveness,
        bridge_identity=bridge_identity,
        send_schedule_message=send_schedule_message,
        lifecycle=LifecycleAccess() if lifecycle is None else lifecycle,
        user=UserAccess() if user is None else user,
    )
    cfg = AuthConfig(
        gateway_token_digest=gateway_token_digest,
        clock=clock,
        mint_secret=mint_secret,
        issuer_url=issuer_url,
    )
    auth = McpAuthService(cfg, bridge)
    hub.on_gone = bridge.delete_subscription
    mcp_service = McpService(
        bridge,
        tools=mcp_tools(bridge.capabilities),
        hub=hub,
        allow_fake_ip_webhooks=allow_fake_ip_webhooks,
    )
    router = create_external_mcp_router(auth, mcp_service, hub)
    local_router = APIRouter()
    if bridge_identity is not None:
        authenticate, authorize = bridge_credentials(bridge_identity)
        service = HostBridgeProtocol(
            writes,
            authenticate,
            authorize,
            bridge_identity.active_bindings,
            RecordedCallBooks(
                writes, load_price_book() if bridge_prices is None else bridge_prices
            ),
            clock,
            sender_lookup=bridge._sender,
            notify=bridge._notify_snapshot,
            on_model_observed=on_bridge_model,
        )
        desktop = DesktopTools(chrome_socket=chrome_socket, computer_socket=computer_socket)
        local_router.include_router(
            bridge_routes(
                bridge_identity,
                claim=session_claims(
                    bridge_identity,
                    birth_service,
                    alias_for=fleet.alias,
                    workspaces={} if workspaces is None else workspaces,
                    loaded=provider_roster.__contains__,
                    instructions=desktop.instructions,
                    notify=bridge._notify_snapshot,
                ),
                backend=bridge,
                capabilities=bridge.capabilities,
                gateway_digest=gateway_token_digest,
                service=service,
                hub=hub,
                notify=bridge._notify_snapshot,
                local_tools=desktop,
            )
        )
    return bridge, router, local_router
