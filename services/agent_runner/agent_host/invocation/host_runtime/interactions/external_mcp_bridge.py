# meiva:note
# The external `/mcp` bridge: builds the host capability service over the `PeerAccess` port and
# mounts the shared operation rows. Peer operations reach the service, not bridge methods.
# meiva:link services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from fastapi import APIRouter

from base.agents.inbox.host_write import NotCurrentHostError
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_schedules import HostScheduleEngine
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import HostScopeCheck
from services.agent_runner.external_mcp import (
    AuthConfig,
    EventHub,
    McpAuthService,
    McpService,
    create_external_mcp_router,
)
from services.agent_runner.external_mcp.client_inbox import ClientInbox

from ..birth import ManagedBirthService
from ..capabilities.bindings import mcp_tools
from ..capabilities.callers import CapabilityRouting
from ..capabilities.directory import DirectoryLabels
from ..capabilities.lifecycle_capability import LifecycleAccess
from ..capabilities.memory import SemanticMemory
from ..capabilities.operator.capability import OperatorAccess
from ..capabilities.peer import HostDeliverFn, PeerAccess, peer_row
from ..capabilities.self_capability import SelfAccess
from ..capabilities.service import HostCapabilityService, MemoryAccess
from ..config import AgentConfig, ManagedBirthFacts
from ..host_db import (
    ensure_host_db,
    host_db_connection,
)
from ..peer.agent_calls import AgentPeerCalls
from ..peer.agent_label import ShownLabels, birth_labels
from ..peer.host_status import HostStatusPeer
from .external_host_state import (
    HostScheduleSubscriptionMixin,
    HostSyncMixin,
    configured_agent_maps,
    read_cluster_running_inbox,
    resolve_agent_target,
)
from .mcp_ops.attached_inbox import client_claim
from .mcp_ops.attached_status import AttachedRunStatusReader
from .mcp_ops.external_oauth import HostOAuthMixin
from .mcp_ops.record_free import RecordFreeInbox
from .questions import HostQuestions
from .steps import HostSteps


@dataclass(slots=True)
class HostExternalMcpBridge(HostOAuthMixin, HostScheduleSubscriptionMixin, HostSyncMixin):
    host_db_path: Path
    local_node: str
    darwin: bool
    clock: Callable[[], datetime]
    allocate_uuid: Callable[[], UUID]
    hub: EventHub
    writes: HostLocalWrites
    provider_roster: Mapping[UUID, Harness]
    aliases: LegacyAgentAliases | None
    turns: HostTurnExecutor
    schedule_engine: HostScheduleEngine
    default_timezone: str | None
    attached_run_status: AttachedRunStatusReader
    birth_service: ManagedBirthService | None = None
    projection: ProjectionReader | None = None
    loop: asyncio.AbstractEventLoop | None = None
    host_deliver: HostDeliverFn | None = None
    agent_calls: AgentPeerCalls | None = None
    peer_status: HostStatusPeer | None = None
    managed_births: Mapping[UUID, ManagedBirthFacts] = field(
        default_factory=dict[UUID, ManagedBirthFacts]
    )
    configured_agents: Sequence[AgentConfig] = ()
    available_harnesses: tuple[str, ...] = ("meiva", "claude_code", "codex", "antigravity")
    memory_root: Path | None = None
    memory_search_uri: str | None = None
    memory_semantic: SemanticMemory | None = None
    send_schedule_message: Callable[[UUID, str, str], None] | None = None
    notify: Callable[[UUID], None] | None = None
    lifecycle: LifecycleAccess = field(default_factory=LifecycleAccess)
    operator: OperatorAccess = field(default_factory=OperatorAccess)
    capabilities: HostCapabilityService = field(init=False)
    labels: ShownLabels = field(init=False)

    def __post_init__(self) -> None:
        self.labels = ShownLabels(
            self.writes, birth_labels(self.configured_agents, self.managed_births)
        )
        delivery = None if self.agent_calls is None else self.agent_calls.delivery
        peer = PeerAccess(
            writes=self.writes,
            turns=self.turns,
            latest_reply=self._latest_reply,
            births=self.birth_service,
            delivery=delivery,
            calls=self.agent_calls,
            host_deliver=self.host_deliver,
            read_running=self._read_cluster_running_inbox,
            read_attached=self.attached_run_status.read_if_attached,
            peer_status=self.peer_status,
            available_harnesses=self.available_harnesses,
            allocate_uuid=self.allocate_uuid,
        )
        self_access = SelfAccess(
            writes=self.writes,
            inbox=self._mailbox(),
            questions=HostQuestions(self.writes, self.clock),
            steps=HostSteps(self.writes, self.clock),
            client_claim=client_claim,
            seed_sync_state=self.seed_sync_state,
            publish_reply=self._publish_agent_reply,
            notify=lambda agent: self._notify_watch(str(agent)),
        )
        self.capabilities = HostCapabilityService(
            open_db=self.open_db,
            clock=self.clock,
            now_iso=self.now_iso,
            local_node=self.local_node,
            engine=self.schedule_engine,
            default_timezone=self.default_timezone,
            routing=CapabilityRouting(self.resolve_target, self._cluster_alias_for),
            memory=MemoryAccess(self.memory_root, self.memory_search_uri, self.memory_semantic),
            births=self.managed_births,
            provider_roster=self.provider_roster,
            directory_labels=DirectoryLabels(
                self.labels.read, lambda: configured_agent_maps(self.configured_agents)[0]
            ),
            peer=peer,
            send_schedule_message=self.send_schedule_message,
            self_access=self_access,
            lifecycle=self.lifecycle,
            operator=self.operator,
        )

    async def _latest_reply(self, agent: UUID, *, authorize: HostScopeCheck) -> str | None:
        if self.projection is None:
            raise RuntimeError("External MCP last message requires the Host projection reader")
        return await self.projection.read_latest_reply(agent, authorize=authorize)

    def now_iso(self) -> str:
        return self.clock().astimezone(UTC).isoformat()

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]:
        return host_db_connection(self.host_db_path, read_only=read_only, darwin=self.darwin)

    def _notify_watch(self, agent_uuid: str) -> None:
        if self.notify is not None:
            self.notify(UUID(agent_uuid))

    async def _publish_agent_reply(self, agent_uuid: str, payload: dict[str, object]) -> None:
        targets = await asyncio.to_thread(self.list_targets_for, agent_uuid)
        _ = await self.hub.publish("agent_reply", agent_uuid, payload, targets)

    def _mailbox(self) -> RecordFreeInbox:
        return RecordFreeInbox(self.writes, self._sender)

    def _sender(self, agent: UUID) -> tuple[str | None, int | None]:
        row = peer_row(
            agent,
            open_db=lambda: self.open_db(read_only=True),
            local_agents=self.provider_roster,
            labels=self.labels.read,
            alias_for=self._cluster_alias_for,
        )
        return row.label, row.alias

    def resolve_target(self, target: int | str) -> UUID | None:
        return resolve_agent_target(
            target,
            provider_roster=self.provider_roster,
            aliases=self.aliases,
            birth_service=self.birth_service,
            managed_births=self.managed_births,
            writes=self.writes,
            open_db=lambda: self.open_db(read_only=True),
        )

    def resolve_alias(self, alias: int) -> UUID | None:
        return self.resolve_target(alias)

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

    def _read_cluster_running_inbox(self, agent: UUID) -> int | None:
        return read_cluster_running_inbox(self.writes, agent)

    async def caller_exists(self, agent_uuid: str) -> bool:
        return await asyncio.to_thread(self.resolve_target, agent_uuid) is not None

    async def has_mcp_inbox(self, agent_uuid: str) -> bool:
        def check() -> bool:
            try:
                with self._mailbox().open(UUID(agent_uuid), write=False):
                    return True
            except (NotCurrentHostError, PermissionError, ValueError):
                return False

        return await asyncio.to_thread(check)

    def inbox_committed(self, agent: UUID, inbox_id: int) -> None:
        try:
            item = self._mailbox().message(agent, inbox_id)
        except (NotCurrentHostError, PermissionError):
            return
        self._publish_event(
            "inbox_message",
            str(agent),
            {**item, "inbox_id": inbox_id, "agent_alias": self._cluster_alias_for(agent)},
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
    turns: HostTurnExecutor,
    schedule_engine: HostScheduleEngine,
    default_timezone: str | None,
    birth_service: ManagedBirthService | None = None,
    projection: ProjectionReader | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
    issuer_url: str | None = None,
    allow_fake_ip_webhooks: bool = False,
    host_deliver: HostDeliverFn | None = None,
    agent_calls: AgentPeerCalls | None = None,
    peer_status: HostStatusPeer | None = None,
    managed_births: Mapping[UUID, ManagedBirthFacts] | None = None,
    configured_agents: Sequence[AgentConfig] = (),
    available_harnesses: tuple[str, ...] = ("meiva", "claude_code", "codex", "antigravity"),
    memory_root: Path | None = None,
    memory_search_uri: str | None = None,
    memory_semantic: SemanticMemory | None = None,
    send_schedule_message: Callable[[UUID, str, str], None] | None = None,
    hub: EventHub | None = None,
    client_inbox: ClientInbox | None = None,
    attached_status: AttachedRunStatusReader,
    lifecycle: LifecycleAccess | None = None,
    operator: OperatorAccess | None = None,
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
        turns=turns,
        schedule_engine=schedule_engine,
        default_timezone=default_timezone,
        birth_service=birth_service,
        projection=projection,
        loop=loop,
        host_deliver=host_deliver,
        agent_calls=agent_calls,
        peer_status=peer_status,
        managed_births={} if managed_births is None else managed_births,
        configured_agents=configured_agents,
        available_harnesses=available_harnesses,
        memory_root=memory_root,
        memory_search_uri=memory_search_uri,
        memory_semantic=memory_semantic,
        attached_run_status=attached_status,
        send_schedule_message=send_schedule_message,
        lifecycle=LifecycleAccess() if lifecycle is None else lifecycle,
        operator=OperatorAccess() if operator is None else operator,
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
        client_inbox=client_inbox,
    )
    return bridge, create_external_mcp_router(auth, mcp_service, hub)
