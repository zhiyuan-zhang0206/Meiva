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

from base.agents.inbox.host_write import NotCurrentHostError, OperationKey
from base.agents.inbox.sqlite_store import read_inbound_fact
from base.agents.incarnation.host_sdk import (
    AgentDirectoryRead,
    AgentDirectoryRow,
    AgentMessageRow,
    AgentStatusRow,
)
from base.agents.to_user.delivery.inline import visible_inline_content
from base.agents.to_user.delivery.sqlite_store import (
    append_inline_publication,
    inline_publications_before,
)
from base.api_contracts.agent_contract import Harness
from base.api_contracts.ask import parse_ask_items
from base.api_contracts.runtime_event import MAX_SEQ
from base.api_contracts.user_delivery import parse_steps_items
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_schedules import HostScheduleEngine
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.external_mcp import (
    AuthConfig,
    EventHub,
    McpAuthService,
    McpService,
    create_external_mcp_router,
)
from services.agent_runner.external_mcp.client_inbox import ClientInbox, ClientScope

from ..birth import ManagedBirthService
from ..capabilities.memory import SemanticMemory
from ..capabilities.service import CapabilityRouting, HostCapabilityService, MemoryAccess
from ..config import AgentConfig, ManagedBirthFacts
from ..host_db import (
    ensure_host_db,
    host_db_connection,
    read_cluster_agent_summaries,
)
from ..peer.agent_calls import AgentPeerCalls
from ..peer.agent_label import ShownLabels, birth_labels, write_label
from ..peer.host_status import HostStatusPeer
from .external_host_state import (
    HostScheduleSubscriptionMixin,
    HostSyncMixin,
    cluster_host_node,
    configured_agent_maps,
    read_cluster_running_inbox,
    resolve_agent_target,
)
from .mcp_ops.attached_inbox import paired_binding
from .mcp_ops.external_mcp_ops import (
    HostDeliverFn,
    cluster_get_last_message,
    cluster_get_status,
    cluster_interrupt_agent,
    cluster_send_message,
    cluster_spawn_agent,
    collect_agents_page,
    list_machines_snapshot,
    memory_read_safe,
    spawn_op_key,
)
from .mcp_ops.external_oauth import HostOAuthMixin
from .mcp_ops.record_free import RecordFreeInbox, require_record_free
from .questions import HostQuestions, QuestionClaimCheck
from .steps import HostSteps


def _claim_client(client: ClientScope | None) -> QuestionClaimCheck:
    if client is None:
        return require_record_free

    def check(conn: Connection) -> None:
        _ = paired_binding(conn, client, allow_current=True)

    return check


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
    birth_service: ManagedBirthService | None = None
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
    notify: Callable[[UUID], None] | None = None
    capabilities: HostCapabilityService = field(init=False)
    labels: ShownLabels = field(init=False)

    def __post_init__(self) -> None:
        self.labels = ShownLabels(
            self.writes, birth_labels(self.configured_agents, self.managed_births)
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
            local_agents=self.provider_roster.keys(),
        )

    def now_iso(self) -> str:
        return self.clock().astimezone(UTC).isoformat()

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]:
        return host_db_connection(self.host_db_path, read_only=read_only, darwin=self.darwin)

    def _notify_watch(self, agent_uuid: str) -> None:
        if self.notify is not None:
            self.notify(UUID(agent_uuid))

    def _mailbox(self) -> RecordFreeInbox:
        return RecordFreeInbox(self.writes, self._sender)

    def _sender(self, agent: UUID) -> tuple[str | None, int | None]:
        row = self._peer_row(agent)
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

    def _cluster_host_node(self, cluster_uuid: UUID) -> str | None:
        return cluster_host_node(self.writes, lambda: self.open_db(read_only=True), cluster_uuid)

    async def register_agent(self, label: str, /) -> dict[str, object]:
        del label
        raise ValueError("Register this MCP identity with the operator before connecting")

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

    async def set_label(
        self, agent_uuid: str, label: str, *, client: ClientScope | None = None
    ) -> dict[str, object]:
        def update() -> str | None:
            with self.writes.local_turn_transaction(UUID(agent_uuid), write=True) as (conn, state):
                if not state.writable:
                    raise NotCurrentHostError("Labels require the current writable Home")
                _claim_client(client)(conn)
                return write_label(conn, label.strip())

        shown = await asyncio.to_thread(update)
        await asyncio.to_thread(self.seed_sync_state, (UUID(agent_uuid),))
        return {
            "agent_alias": self._cluster_alias_for(UUID(agent_uuid)),
            "agent_uuid": agent_uuid,
            "label": shown,
        }

    async def get_inbox(
        self, agent_uuid: str, *, unread_only: bool, after_id: int, limit: int
    ) -> list[dict[str, object]]:
        return await asyncio.to_thread(
            self._mailbox().pull,
            UUID(agent_uuid),
            unread_only=unread_only,
            after_id=after_id,
            limit=limit,
        )

    async def ack_inbox(self, agent_uuid: str, inbox_ids: Sequence[int]) -> int:
        acked = await asyncio.to_thread(self._mailbox().ack, UUID(agent_uuid), inbox_ids)
        if acked:
            self._notify_watch(agent_uuid)
        return acked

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

    async def display_to_user(
        self,
        agent_uuid: str,
        content: str,
        *,
        suggestions: Sequence[str] | None = None,
        inbox_id: int | None = None,
        operation_key: str | None = None,
    ) -> dict[str, object]:
        agent = UUID(agent_uuid)
        visible = visible_inline_content(content)
        if visible is None:
            raise ValueError("The publication requires visible content")
        key = operation_key or spawn_op_key(self.allocate_uuid, "mcp-display")

        def commit() -> dict[str, object]:
            with self._mailbox().open(agent, write=True) as conn:
                if inbox_id is not None and read_inbound_fact(conn, agent, inbox_id) is None:
                    raise ValueError("Publication inbox reference is unavailable")
                item = append_inline_publication(
                    conn,
                    key,
                    visible,
                    created_at=self.clock(),
                    suggestions=tuple(suggestions or ()),
                )
            return {
                "id": item.id,
                "display_id": item.id,
                "agent_uuid": agent_uuid,
                "agent_alias": self._cluster_alias_for(agent),
                "inbox_id": inbox_id,
                "content": item.content,
                "suggestions": list(item.suggestions),
                "operation_key": key,
                "created_at": item.created_at.isoformat(),
                "read_at": None,
            }

        wire = await asyncio.to_thread(commit)
        targets = await asyncio.to_thread(self.list_targets_for, agent_uuid)
        _ = await self.hub.publish("agent_reply", agent_uuid, wire, targets)
        self._notify_watch(agent_uuid)
        return wire

    async def ask(
        self,
        agent_uuid: str,
        questions: Sequence[Mapping[str, object]],
        *,
        operation_key: str | None = None,
        client: ClientScope | None = None,
    ) -> dict[str, object]:
        agent = UUID(agent_uuid)
        key = operation_key or spawn_op_key(self.allocate_uuid, "mcp-ask")
        result = await asyncio.to_thread(
            HostQuestions(self.writes, self.clock).ask,
            agent,
            parse_ask_items(list(questions)),
            OperationKey(key),
            _claim_client(client),
        )
        self._notify_watch(agent_uuid)
        return {
            "agent_alias": self._cluster_alias_for(agent),
            "agent_uuid": agent_uuid,
            "question_ids": result.ids,
            "operation_key": key,
        }

    async def close_question(
        self, agent_uuid: str, question_id: int, *, client: ClientScope | None = None
    ) -> dict[str, object]:
        agent = UUID(agent_uuid)
        await asyncio.to_thread(
            HostQuestions(self.writes, self.clock).close,
            agent,
            question_id,
            _claim_client(client),
        )
        self._notify_watch(agent_uuid)
        return {
            "agent_alias": self._cluster_alias_for(agent),
            "agent_uuid": agent_uuid,
            "question_id": question_id,
            "closed": True,
        }

    async def list_open_questions(
        self, agent_uuid: str, *, client: ClientScope | None = None
    ) -> list[dict[str, object]]:
        agent = UUID(agent_uuid)
        rows = await asyncio.to_thread(
            HostQuestions(self.writes, self.clock).read, agent, claim=_claim_client(client)
        )
        return [q.model_dump(mode="json") for q in rows]

    async def set_steps(
        self,
        agent_uuid: str,
        steps: Sequence[Mapping[str, object]],
        *,
        client: ClientScope | None = None,
    ) -> dict[str, object]:
        agent = UUID(agent_uuid)
        snapshot = await asyncio.to_thread(
            HostSteps(self.writes, self.clock).set,
            agent,
            parse_steps_items(list(steps)),
            _claim_client(client),
        )
        self._notify_watch(agent_uuid)
        return {
            "agent_alias": self._cluster_alias_for(agent),
            "agent_uuid": agent_uuid,
            **snapshot.model_dump(mode="json"),
        }

    async def read_agent_directory(
        self,
        *,
        display_to_user: bool | None = None,
        query: str | None = None,
        before_alias: int | None = None,
        limit: int = 100,
    ) -> AgentDirectoryRead:
        cfg_display, _ = configured_agent_maps(self.configured_agents)
        return await asyncio.to_thread(
            collect_agents_page,
            open_db=lambda: self.open_db(read_only=True),
            provider_roster=self.provider_roster,
            managed_births=self.managed_births,
            cluster_alias_for=self._cluster_alias_for,
            labels=self.labels.read,
            configured_display=cfg_display,
            display_to_user=display_to_user,
            query=query,
            before_alias=before_alias,
            limit=limit,
        )

    async def list_agents(
        self,
        *,
        display_to_user: bool | None = None,
        query: str | None = None,
        before_alias: int | None = None,
        limit: int = 100,
    ) -> dict[str, object]:
        page = await self.read_agent_directory(
            display_to_user=display_to_user, query=query, before_alias=before_alias, limit=limit
        )
        return page.model_dump(mode="json", exclude={"result"})

    def _peer_row(self, target: UUID) -> AgentDirectoryRow:
        uuid = str(target)
        alias = self._cluster_alias_for(target)
        if target in self.provider_roster:
            return AgentDirectoryRow(
                uuid=uuid, alias=alias, label=self.labels.read((target,))[target]
            )
        with self.open_db(read_only=True) as conn:
            for summary in read_cluster_agent_summaries(conn):
                if summary.agent_uuid == uuid:
                    return AgentDirectoryRow(
                        uuid=uuid, alias=alias or summary.agent_id, label=summary.name
                    )
        return AgentDirectoryRow(uuid=uuid, alias=alias, label=None)

    async def read_peer_status(self, target: int | str) -> AgentStatusRow:
        resolved = await asyncio.to_thread(self.resolve_target, target)
        if resolved is None:
            raise LookupError(f"Unknown agent: {target}")
        row = await asyncio.to_thread(self._peer_row, resolved)
        host_node = await asyncio.to_thread(self._cluster_host_node, resolved)
        status = await cluster_get_status(
            cluster_uuid=resolved,
            host_node=host_node,
            local_node=self.local_node,
            read_running=self._read_cluster_running_inbox,
            agent_calls=self.agent_calls,
            open_db=lambda: self.open_db(read_only=True),
        )
        return AgentStatusRow(uuid=row.uuid, alias=row.alias, label=row.label, status=status)

    async def get_status(self, target: int | str) -> dict[str, object]:
        return (await self.read_peer_status(target)).model_dump(mode="json")

    async def read_peer_message(self, target: int | str) -> AgentMessageRow:
        resolved = await asyncio.to_thread(self.resolve_target, target)
        if resolved is None:
            raise LookupError(f"Unknown agent: {target}")
        row = await asyncio.to_thread(self._peer_row, resolved)
        message = await asyncio.to_thread(self._latest_inline, resolved)
        if message is None:
            host_node = await asyncio.to_thread(self._cluster_host_node, resolved)
            message = await cluster_get_last_message(
                cluster_uuid=resolved,
                host_node=host_node,
                local_node=self.local_node,
                turns=self.turns,
                agent_calls=self.agent_calls,
            )
        return AgentMessageRow(uuid=row.uuid, alias=row.alias, label=row.label, text=message)

    def _latest_inline(self, agent: UUID) -> str | None:
        try:
            with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
                rows = inline_publications_before(conn, MAX_SEQ, 1)
                return rows[0].content if rows else None
        except NotCurrentHostError:
            return None

    async def get_last_message(self, target: int | str) -> dict[str, object]:
        return (await self.read_peer_message(target)).model_dump(mode="json")

    async def send_message(
        self,
        to: int | str,
        content: str,
        *,
        from_agent_uuid: str,
        operation_key: str | None = None,
    ) -> dict[str, object]:
        op_key = operation_key or spawn_op_key(self.allocate_uuid, "ext-mcp")
        principal = f"agent:{from_agent_uuid}"
        resolved = await asyncio.to_thread(self.resolve_target, to)
        if resolved is None:
            raise LookupError(f"Unknown agent: {to}")
        row = await asyncio.to_thread(self._peer_row, resolved)
        host_node = await asyncio.to_thread(self._cluster_host_node, resolved)
        inbox_id = await cluster_send_message(
            writes=self.writes,
            host_deliver=self.host_deliver,
            local_node=self.local_node,
            cluster_uuid=resolved,
            host_node=host_node,
            principal=principal,
            op_key=op_key,
            content=content,
        )
        return {**row.model_dump(mode="json"), "delivered": True, "inbox_id": inbox_id}

    def _resolve_fork_parent(self, fork_from: int | str) -> UUID:
        resolved = self.resolve_target(fork_from)
        if resolved is None:
            raise LookupError(f"Unknown fork_from agent: {fork_from}")
        return resolved

    async def spawn_agent(self, params: Mapping[str, object], *, spawner: str) -> dict[str, object]:
        if self.birth_service is None:
            raise RuntimeError("Agent spawning is not configured on this host")
        if not await self.caller_exists(spawner):
            raise LookupError(f"Unknown caller UUID: {spawner}")
        return await cluster_spawn_agent(
            births=self.birth_service,
            params=params,
            spawner_uuid=UUID(spawner),
            local_node=self.local_node,
            provider_roster=self.provider_roster,
            agent_calls=self.agent_calls,
            resolve_fork_parent=self._resolve_fork_parent,
        )

    async def interrupt_agent(
        self, target: int | str, *, message: str | None = None, operation_key: str | None = None
    ) -> dict[str, object]:
        resolved = await asyncio.to_thread(self.resolve_target, target)
        if resolved is None:
            raise LookupError(f"Unknown agent: {target}")
        row = await asyncio.to_thread(self._peer_row, resolved)
        host_node = await asyncio.to_thread(self._cluster_host_node, resolved)
        result = await cluster_interrupt_agent(
            writes=self.writes,
            turns=self.turns,
            cluster_uuid=resolved,
            host_node=host_node,
            local_node=self.local_node,
            alias=self._cluster_alias_for(resolved),
            read_running=self._read_cluster_running_inbox,
            allocate_op_key=lambda: spawn_op_key(self.allocate_uuid, "ext-int"),
            agent_calls=self.agent_calls,
            message=message,
            operation_key=operation_key,
        )
        return {
            **row.model_dump(mode="json"),
            "interrupted": result["interrupted"],
            "inbox_id": result.get("inbox_id"),
        }

    async def list_machines(self) -> list[dict[str, object]]:
        return await list_machines_snapshot(
            writes=self.writes,
            open_db=lambda: self.open_db(read_only=True),
            local_node=self.local_node,
            available_harnesses=self.available_harnesses,
            peer_status=self.peer_status,
        )

    async def memory_search(self, query: str, *, k: int = 5) -> list[dict[str, object]]:
        return await self.capabilities.memory_search(query, k=k)

    async def memory_read(self, path: str) -> dict[str, object]:
        return await asyncio.to_thread(memory_read_safe, self.memory_root, path)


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
    hub: EventHub | None = None,
    client_inbox: ClientInbox | None = None,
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
        bridge, hub=hub, allow_fake_ip_webhooks=allow_fake_ip_webhooks, client_inbox=client_inbox
    )
    return bridge, create_external_mcp_router(auth, mcp_service, hub)
