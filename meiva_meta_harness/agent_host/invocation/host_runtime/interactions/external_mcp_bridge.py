# meiva:note
# The external `/mcp` bridge: builds the host capability service over the `PeerAccess` port and
# mounts the shared operation rows. Peer operations reach the service, not bridge methods.
# meiva:link meiva_meta_harness/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from fastapi import APIRouter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.host.self_capability import INBOX_MESSAGE_EVENT_TYPE
from base.lm.pricing import PriceBook
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites, HostScopeCheck
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.peer import PeerDelivery
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    ReadPeerDirectory,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    ShownLabels,
    birth_labels,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.turn_calls import (
    TurnCancelPort,
)
from meiva_meta_harness.agent_host.invocation.host_schedules import HostScheduleEngine
from meiva_meta_harness.browser_http.external_mcp import (
    AuthConfig,
    EventHub,
    McpAuthService,
    McpService,
    create_external_mcp_router,
)
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.domain.peer_contract.legacy_aliases import LegacyAgentAliases

from ..birth import ManagedBirthService
from ..capabilities.bindings import mcp_tools
from ..capabilities.callers import CapabilityRouting
from ..capabilities.directory import DirectoryLabels
from ..capabilities.lifecycle_capability import LifecycleAccess
from ..capabilities.memory import SemanticMemory
from ..capabilities.peer import HostDeliverFn, PeerAccess, PeerCalls, PeerStatusReader, peer_row
from ..capabilities.self_capability import SelfAccess
from ..capabilities.service import HostCapabilityService, MemoryAccess, UnknownAgentError
from ..capabilities.user.capability import UserAccess
from ..config import AgentConfig, ManagedBirthFacts
from ..host_db import (
    ensure_host_db,
    host_db_connection,
)
from ..host_db.bridge_identity import BridgeIdentityStore
from .bridge_daemon.events import BridgeBackgroundStore, default_bridge_prices
from .bridge_daemon.service import HostBridgeProtocol
from .mcp_ops.attached_status import AttachedRunStatusReader
from .mcp_ops.bridge_routes import bridge_credentials, bridge_routes, session_claims
from .mcp_ops.external_host_state import (
    HostScheduleSubscriptionMixin,
    configured_agent_maps,
    resolve_local_agent,
)
from .mcp_ops.external_oauth import HostOAuthMixin
from .mcp_ops.record_free import ClientInbox, require_bridge, require_record_free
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
    aliases: LegacyAgentAliases | None
    delivery: TurnCancelPort
    schedule_engine: HostScheduleEngine
    default_timezone: str | None
    attached_run_status: AttachedRunStatusReader
    bridge_identity: BridgeIdentityStore | None = None
    birth_service: ManagedBirthService | None = None
    projection: ProjectionReader | None = None
    loop: asyncio.AbstractEventLoop | None = None
    host_deliver: HostDeliverFn | None = None
    agent_calls: PeerCalls | None = None
    message_outbox: PeerDelivery | None = None
    peer_status: PeerStatusReader | None = None
    peer_directory: ReadPeerDirectory | None = None
    managed_births: Mapping[UUID, ManagedBirthFacts] = field(
        default_factory=dict[UUID, ManagedBirthFacts]
    )
    configured_agents: Sequence[AgentConfig] = ()
    available_harnesses: tuple[str, ...] = ("meiva", "claude_code", "codex", "antigravity")
    memory_root: Path | None = None
    memory_search_uri: str | None = None
    memory_semantic: SemanticMemory | None = None
    memory_cluster_token: str | None = field(default=None, repr=False)
    send_schedule_message: Callable[[UUID, str, str], None] | None = None
    notify: Callable[[UUID], None] | None = None
    steps_notify: Callable[[UUID], None] | None = None
    lifecycle: LifecycleAccess = field(default_factory=LifecycleAccess)
    user: UserAccess = field(default_factory=UserAccess)
    read_active: Callable[[UUID], Awaitable[bool]] | None = None
    capabilities: HostCapabilityService = field(init=False)
    labels: ShownLabels = field(init=False)

    def __post_init__(self) -> None:
        self.labels = ShownLabels(
            self.writes, birth_labels(self.configured_agents, self.managed_births)
        )
        peer = PeerAccess(
            writes=self.writes,
            turns=self.delivery,
            latest_reply=self._latest_reply,
            births=self.birth_service,
            delivery=self.message_outbox,
            calls=self.agent_calls,
            host_deliver=self.host_deliver,
            read_running=self._read_cluster_turn_id,
            read_attached=self.attached_run_status.read_if_attached,
            read_active=self.read_active,
            peer_status=self.peer_status,
            directory=self.peer_directory,
            available_harnesses=self.available_harnesses,
            allocate_uuid=self.allocate_uuid,
        )
        self_access = SelfAccess(
            writes=self.writes,
            inbox=self._mailbox(),
            questions=HostQuestions(self.writes, self.clock),
            steps=HostSteps(self.writes, self.clock, self.steps_notify),
            record_free_check=require_record_free,
            bridge_inbox=ClientInbox(self.writes, self._sender, require_bridge),
            require_claimed=None
            if self.bridge_identity is None
            else self.bridge_identity.require_active,
            pull_observed=self.record_cloud_pull,
            publish_reply=self._publish_agent_reply,
            notify=self._notify_snapshot,
        )
        self.capabilities = HostCapabilityService(
            open_db=self.open_db,
            clock=self.clock,
            now_iso=self.now_iso,
            local_node=self.local_node,
            engine=self.schedule_engine,
            default_timezone=self.default_timezone,
            routing=CapabilityRouting(self.resolve_target, self._cluster_alias_for),
            memory=MemoryAccess(
                self.memory_root,
                self.memory_search_uri,
                self.memory_semantic,
                cluster_token=self.memory_cluster_token,
            ),
            births=self.managed_births,
            provider_roster=self.provider_roster,
            directory_labels=DirectoryLabels(
                self.labels.read, lambda: configured_agent_maps(self.configured_agents)[0]
            ),
            peer=peer,
            send_schedule_message=self.send_schedule_message,
            self_access=self_access,
            lifecycle=self.lifecycle,
            user=self.user,
        )

    async def _latest_reply(self, agent: UUID, *, authorize: HostScopeCheck) -> str | None:
        if self.projection is None:
            raise RuntimeError("External MCP last message requires the Host projection reader")
        return await self.projection.read_latest_reply(agent, authorize=authorize)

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
        return ClientInbox(self.writes, self._sender, require_record_free)

    def _sender(self, agent: UUID) -> tuple[str | None, int | None]:
        row = peer_row(
            agent,
            local_agents=self.provider_roster,
            labels=self.labels.read,
            alias_for=self._cluster_alias_for,
        )
        return row.label, row.alias

    def resolve_target(self, target: int | str) -> UUID | None:
        return resolve_local_agent(
            target,
            provider_roster=self.provider_roster,
            aliases=self.aliases,
            birth_service=self.birth_service,
            managed_births=self.managed_births,
            writes=self.writes,
        )

    async def resolve_alias(self, alias: int) -> UUID | None:
        try:
            return await self.capabilities.resolve_agent(alias)
        except UnknownAgentError:
            return None

    def _cluster_alias_for(self, agent: UUID) -> int | None:
        if self.aliases is not None and (found := self.aliases.by_agent.get(agent)) is not None:
            return found
        if (
            self.birth_service is not None
            and (found := self.birth_service.number(agent)) is not None
        ):
            return found
        birth = self.managed_births.get(agent)
        return None if birth is None else birth.alias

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
                agent_alias=self._cluster_alias_for(agent),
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
    state_dir: Path,
    local_node: str,
    darwin: bool,
    gateway_token_digest: str,
    clock: Callable[[], datetime],
    allocate_uuid: Callable[[], UUID],
    mint_secret: Callable[[], str],
    writes: HostLocalWrites,
    provider_roster: Mapping[UUID, Harness],
    aliases: LegacyAgentAliases | None,
    delivery: TurnCancelPort,
    schedule_engine: HostScheduleEngine,
    default_timezone: str | None,
    birth_service: ManagedBirthService | None = None,
    projection: ProjectionReader | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
    issuer_url: str | None = None,
    allow_fake_ip_webhooks: bool = False,
    host_deliver: HostDeliverFn | None = None,
    agent_calls: PeerCalls | None = None,
    message_outbox: PeerDelivery | None = None,
    peer_status: PeerStatusReader | None = None,
    peer_directory: ReadPeerDirectory | None = None,
    managed_births: Mapping[UUID, ManagedBirthFacts] | None = None,
    configured_agents: Sequence[AgentConfig] = (),
    available_harnesses: tuple[str, ...] = ("meiva", "claude_code", "codex", "antigravity"),
    memory_root: Path | None = None,
    memory_search_uri: str | None = None,
    memory_semantic: SemanticMemory | None = None,
    memory_cluster_token: str | None = None,
    send_schedule_message: Callable[[UUID, str, str], None] | None = None,
    steps_notify: Callable[[UUID], None] | None = None,
    hub: EventHub | None = None,
    bridge_identity: BridgeIdentityStore | None = None,
    bridge_background: BridgeBackgroundStore | None = None,
    bridge_prices: PriceBook | None = None,
    on_bridge_model: Callable[[UUID, str | None, str | None], bool] | None = None,
    attached_status: AttachedRunStatusReader,
    read_active: Callable[[UUID], Awaitable[bool]] | None = None,
    lifecycle: LifecycleAccess | None = None,
    user: UserAccess | None = None,
    workspaces: Mapping[UUID, Path] | None = None,
) -> tuple[HostExternalMcpBridge, APIRouter]:
    host_db_path = ensure_host_db(state_dir, darwin=darwin)
    hub = hub or EventHub(
        clock=clock, allow_fake_ip_webhooks=allow_fake_ip_webhooks, mint_secret=mint_secret
    )
    bridge = HostExternalMcpBridge(
        host_db_path=host_db_path,
        local_node=local_node,
        darwin=darwin,
        clock=clock,
        allocate_uuid=allocate_uuid,
        hub=hub,
        writes=writes,
        provider_roster=provider_roster,
        aliases=aliases,
        delivery=delivery,
        schedule_engine=schedule_engine,
        default_timezone=default_timezone,
        birth_service=birth_service,
        projection=projection,
        loop=loop,
        host_deliver=host_deliver,
        agent_calls=agent_calls,
        message_outbox=message_outbox,
        peer_status=peer_status,
        peer_directory=peer_directory,
        managed_births={} if managed_births is None else managed_births,
        configured_agents=configured_agents,
        available_harnesses=available_harnesses,
        memory_root=memory_root,
        memory_search_uri=memory_search_uri,
        memory_semantic=memory_semantic,
        memory_cluster_token=memory_cluster_token,
        attached_run_status=attached_status,
        read_active=read_active,
        bridge_identity=bridge_identity,
        send_schedule_message=send_schedule_message,
        steps_notify=steps_notify,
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
    hub.on_delivered = bridge.record_notification_delivery
    mcp_service = McpService(
        bridge,
        tools=mcp_tools(bridge.capabilities),
        hub=hub,
        allow_fake_ip_webhooks=allow_fake_ip_webhooks,
    )
    router = create_external_mcp_router(auth, mcp_service, hub)
    if bridge_identity is not None:
        authenticate, authorize = bridge_credentials(bridge_identity)
        service = HostBridgeProtocol(
            writes,
            authenticate,
            authorize,
            bridge_identity.active_bindings,
            sender_lookup=bridge._sender,
            notify=bridge._notify_snapshot,
            background=bridge_background,
            prices=default_bridge_prices() if bridge_prices is None else bridge_prices,
            on_model_observed=on_bridge_model,
        )
        router.include_router(
            bridge_routes(
                bridge_identity,
                claim=session_claims(
                    bridge_identity,
                    birth_service,
                    alias_for=bridge._cluster_alias_for,
                    workspaces={} if workspaces is None else workspaces,
                    notify=bridge._notify_snapshot,
                ),
                backend=bridge,
                capabilities=bridge.capabilities,
                gateway_digest=gateway_token_digest,
                service=service,
                hub=hub,
                notify=bridge._notify_snapshot,
            )
        )
    return bridge, router
