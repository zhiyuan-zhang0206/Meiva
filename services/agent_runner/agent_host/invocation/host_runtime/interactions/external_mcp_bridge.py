from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from fastapi import APIRouter

from base.agents.inbox.host_write import OperationKey, OriginPrincipal
from base.agents.incarnation.host_sdk import (
    AgentDirectoryRead,
    AgentDirectoryRow,
    AgentMessageRow,
    AgentStatusRow,
)
from base.api_contracts.agent_contract import Harness
from base.api_contracts.ask import parse_ask_items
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

from ..birth import ManagedBirthService
from ..capabilities.memory import SemanticMemory
from ..capabilities.service import CapabilityRouting, HostCapabilityService, MemoryAccess
from ..config import AgentConfig, ManagedBirthFacts
from ..host_db import (
    ExternalAgentRecord,
    ExternalAgentStore,
    HostRuntimeStateMixin,
    build_external_roster_rows,
    ensure_host_db,
    host_db_connection,
    read_cluster_agent_summaries,
)
from ..host_db.external_work_steps import next_status_for_work_steps, resolve_work_step_turn_key
from ..peer.agent_calls import AgentPeerCalls
from ..peer.agent_label import ShownLabels, birth_labels
from ..peer.host_status import HostStatusPeer
from .external_host_state import (
    HostScheduleSubscriptionMixin,
    HostSyncMixin,
    cluster_host_node,
    configured_agent_maps,
    external_sender_context,
    read_cluster_running_inbox,
    resolve_agent_target,
)
from .external_http import (
    ExternalWatch,
    format_utc,
    parse_work_step_inputs,
)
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
from .quote_admission import format_external_inbox_content


@dataclass(slots=True)
class HostExternalMcpBridge(
    HostOAuthMixin, HostScheduleSubscriptionMixin, HostRuntimeStateMixin, HostSyncMixin
):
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
    store: ExternalAgentStore = field(default_factory=ExternalAgentStore)
    external_watch: ExternalWatch = field(default_factory=lambda: ExternalWatch("ext-mcp-watch"))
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
            agents=self.store,
            engine=self.schedule_engine,
            default_timezone=self.default_timezone,
            routing=CapabilityRouting(self.resolve_target, self._cluster_alias_for),
            memory=MemoryAccess(self.memory_root, self.memory_search_uri, self.memory_semantic),
            births=self.managed_births,
            local_agents=self.provider_roster.keys(),
        )

    def now_iso(self) -> str:
        return format_utc(self.clock())

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]:
        return host_db_connection(self.host_db_path, read_only=read_only, darwin=self.darwin)

    def _notify_watch(self, agent_uuid: str) -> None:
        with suppress(ValueError):
            self.external_watch.publish(UUID(agent_uuid))

    def _get_ext(self, conn: Connection, agent_uuid: str) -> ExternalAgentRecord:
        ext = self.store.get_by_uuid(conn, agent_uuid)
        if ext is None:
            raise LookupError(f"Unknown external agent UUID: {agent_uuid}")
        return ext

    def resolve_external(self, target: int | str) -> ExternalAgentRecord | None:
        with self.open_db(read_only=True) as conn:
            return (
                self.store.get_by_alias(conn, target)
                if isinstance(target, int)
                else self.store.get_by_uuid(conn, target)
            )

    def resolve_target(self, target: int | str) -> ExternalAgentRecord | UUID | None:
        return resolve_agent_target(
            target,
            store=self.store,
            provider_roster=self.provider_roster,
            aliases=self.aliases,
            birth_service=self.birth_service,
            managed_births=self.managed_births,
            local_node=self.local_node,
            writes=self.writes,
            open_db=lambda: self.open_db(read_only=True),
        )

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

    def _deliver_external_record(
        self,
        ext: ExternalAgentRecord,
        *,
        from_principal: str,
        from_alias: int | None,
        content: str,
        operation_key: str,
    ) -> int:
        with self.open_db() as conn:
            item, created = self.store.enqueue_inbox(
                conn,
                agent_uuid=ext.uuid,
                from_principal=from_principal,
                from_alias=from_alias,
                content=content,
                operation_key=operation_key,
                now=self.now_iso(),
            )
        if created:
            self._publish_event(
                "inbox_message",
                ext.uuid,
                {
                    "inbox_id": item.id,
                    "agent_alias": ext.alias,
                    "from_principal": from_principal,
                    "from_alias": from_alias,
                    "content": content,
                    "operation_key": operation_key,
                    "created_at": item.created_at,
                },
            )
            self._notify_watch(ext.uuid)
        return item.id

    def deliver_to_external(
        self,
        target: UUID | int,
        principal: OriginPrincipal,
        content: str,
        operation_key: OperationKey,
    ) -> int | None:
        """A message for an external agent, by id or number: its inbox id, or None for none."""
        resolved = self.resolve_target(target if isinstance(target, int) else str(target))
        if not isinstance(resolved, ExternalAgentRecord):
            return None
        ext = resolved
        sender = principal.value.removeprefix("agent:")
        alias = None if sender == principal.value else self._cluster_alias_for(UUID(sender))
        return self._deliver_external_record(
            ext,
            from_principal=principal.value,
            from_alias=alias,
            content=content,
            operation_key=operation_key.value,
        )

    def read_external_last_message(self, target: int | str) -> tuple[bool, str | None]:
        ext = self.resolve_external(target)
        if ext is None:
            return False, None
        with self.open_db(read_only=True) as conn:
            reply = self.store.read_latest_reply(conn, ext.uuid)
        return True, None if reply is None else reply.content

    def list_node_roster(self, *, live: bool) -> list[dict[str, object]]:
        with self.open_db(read_only=True) as conn:
            return build_external_roster_rows(self.store, conn, live=live)

    def _active_used_aliases(self) -> set[int]:
        agents = (
            {e.agent for e in self.configured_agents}
            | set(self.managed_births)
            | set(self.provider_roster)
        )
        if self.aliases is not None:
            agents.update(self.aliases.by_agent)
        return {alias for uid in agents if (alias := self._cluster_alias_for(uid)) is not None}

    async def register_agent(self, label: str) -> dict[str, object]:
        used_aliases = self._active_used_aliases()

        def run() -> ExternalAgentRecord:
            now = self.now_iso()
            with self.open_db() as conn:
                return self.store.register_agent(
                    conn,
                    label=label,
                    connected_host=self.local_node,
                    now=now,
                    allocate_uuid=lambda: str(self.allocate_uuid()),
                    used_aliases=used_aliases,
                )

        rec = await asyncio.to_thread(run)
        return {"uuid": rec.uuid, "alias": rec.alias, "label": rec.label}

    async def caller_exists(self, agent_uuid: str) -> bool:
        return await asyncio.to_thread(self.resolve_target, agent_uuid) is not None

    async def has_mcp_inbox(self, agent_uuid: str) -> bool:
        return await asyncio.to_thread(self.resolve_external, agent_uuid) is not None

    async def set_label(self, agent_uuid: str, label: str) -> dict[str, object]:
        updated = await self.capabilities.set_label(agent_uuid, label)
        return {"agent_alias": updated.alias, "agent_uuid": updated.uuid, "label": updated.label}

    async def get_inbox(
        self, agent_uuid: str, *, unread_only: bool, after_id: int, limit: int
    ) -> list[dict[str, object]]:
        def run() -> list[dict[str, object]]:
            with self.open_db(read_only=True) as conn:
                ext = self._get_ext(conn, agent_uuid)
                items = self.store.read_inbox(
                    conn, ext.uuid, unread_only=unread_only, after_id=after_id, limit=limit
                )
            return [
                {
                    "id": i.id,
                    "from_principal": (
                        f"agent:{i.from_principal.removeprefix('external:')}"
                        if i.from_principal.startswith("external:") and i.from_alias is not None
                        else i.from_principal
                    ),
                    "from_alias": i.from_alias,
                    "content": format_external_inbox_content(i.content, i.quote_json),
                    "operation_key": i.operation_key,
                    "created_at": i.created_at,
                    "acked_at": i.acked_at,
                }
                for i in items
            ]

        return await asyncio.to_thread(run)

    async def ack_inbox(self, agent_uuid: str, inbox_ids: Sequence[int]) -> int:
        def run() -> int:
            with self.open_db() as conn:
                ext = self._get_ext(conn, agent_uuid)
                return self.store.ack_inbox(conn, ext.uuid, inbox_ids, now=self.now_iso())

        acked = await asyncio.to_thread(run)
        if acked > 0:
            self._notify_watch(agent_uuid)
        return acked

    async def display_to_user(
        self,
        agent_uuid: str,
        content: str,
        *,
        suggestions: Sequence[str] | None = None,
        inbox_id: int | None = None,
        operation_key: str | None = None,
    ) -> dict[str, object]:
        def run() -> dict[str, object]:
            reply_key = operation_key or spawn_op_key(self.allocate_uuid, "ext-display")
            with self.open_db() as conn:
                ext = self._get_ext(conn, agent_uuid)
                now_iso = self.now_iso()
                reply = self.store.display_to_user(
                    conn,
                    agent_uuid=ext.uuid,
                    content=content,
                    suggestions=tuple(suggestions or ()),
                    inbox_id=inbox_id,
                    reply_key=reply_key,
                    now=now_iso,
                )
                if ext.status == "running":
                    _ = self.store.update_status(conn, ext.uuid, status="online", now=now_iso)
            return {
                "id": reply.id,
                "display_id": reply.id,
                "agent_alias": ext.alias,
                "agent_uuid": ext.uuid,
                "inbox_id": reply.inbox_id,
                "content": reply.content,
                "suggestions": list(reply.suggestions),
                "operation_key": reply.reply_key,
                "created_at": reply.created_at,
                "read_at": reply.read_at,
            }

        wire = await asyncio.to_thread(run)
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
    ) -> dict[str, object]:
        batch = parse_ask_items(list(questions))

        def run() -> tuple[ExternalAgentRecord, list[int], str]:
            op_key = operation_key or spawn_op_key(self.allocate_uuid, "ext-ask")
            with self.open_db() as conn:
                ext = self._get_ext(conn, agent_uuid)
                res = self.store.ask_questions(
                    conn, agent_uuid=ext.uuid, body=batch, operation_key=op_key, now=self.clock()
                )
            return ext, res.ids, op_key

        ext, ids, op_key = await asyncio.to_thread(run)
        self._notify_watch(ext.uuid)
        return {
            "agent_alias": ext.alias,
            "agent_uuid": ext.uuid,
            "question_ids": ids,
            "operation_key": op_key,
        }

    async def close_question(self, agent_uuid: str, question_id: int) -> dict[str, object]:
        def run() -> ExternalAgentRecord:
            with self.open_db() as conn:
                ext = self._get_ext(conn, agent_uuid)
                self.store.close_question(
                    conn, agent_uuid=ext.uuid, question_id=question_id, now=self.now_iso()
                )
            return ext

        ext = await asyncio.to_thread(run)
        self._notify_watch(ext.uuid)
        return {
            "agent_alias": ext.alias,
            "agent_uuid": ext.uuid,
            "question_id": question_id,
            "closed": True,
        }

    async def list_open_questions(self, agent_uuid: str) -> list[dict[str, object]]:
        def run() -> list[dict[str, object]]:
            with self.open_db(read_only=True) as conn:
                ext = self._get_ext(conn, agent_uuid)
                return [
                    q.model_dump(mode="json")
                    for q in self.store.list_open_questions(conn, ext.uuid)
                ]

        return await asyncio.to_thread(run)

    async def set_steps(
        self, agent_uuid: str, steps: Sequence[Mapping[str, object]]
    ) -> dict[str, object]:
        parsed = parse_steps_items(list(steps))

        def run() -> tuple[str, dict[str, object]]:
            with self.open_db() as conn:
                ext = self._get_ext(conn, agent_uuid)
                snap = self.store.write_steps(
                    conn, agent_uuid=ext.uuid, items=parsed, now=self.clock()
                )
            return ext.uuid, {
                "agent_alias": ext.alias,
                "agent_uuid": ext.uuid,
                **snap.model_dump(mode="json"),
            }

        ext_uuid, payload = await asyncio.to_thread(run)
        self._notify_watch(ext_uuid)
        return payload

    async def report_work_steps(
        self,
        agent_uuid: str,
        steps: Sequence[Mapping[str, object]],
        *,
        turn_key: str | None = None,
        inbox_id: int | None = None,
        display_id: int | None = None,
    ) -> dict[str, object]:
        resolved_turn_key = resolve_work_step_turn_key(turn_key, inbox_id, display_id)
        parsed_steps = parse_work_step_inputs(steps)

        def run() -> tuple[ExternalAgentRecord, int]:
            now_iso = self.now_iso()
            with self.open_db() as conn:
                ext = self._get_ext(conn, agent_uuid)
                stored = self.store.upsert_work_steps(
                    conn,
                    agent_uuid=ext.uuid,
                    turn_key=resolved_turn_key,
                    steps=parsed_steps,
                    inbox_id=inbox_id,
                    display_id=display_id,
                    now=now_iso,
                )
                if (nxt := next_status_for_work_steps(ext.status, parsed_steps)) is not None:
                    _ = self.store.update_status(conn, ext.uuid, status=nxt, now=now_iso)
            return ext, len(stored)

        ext, upserted = await asyncio.to_thread(run)
        self._notify_watch(ext.uuid)
        return {
            "agent_alias": ext.alias,
            "agent_uuid": ext.uuid,
            "turn_key": resolved_turn_key,
            "upserted": upserted,
            "inbox_id": inbox_id,
            "display_id": display_id,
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
            store=self.store,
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

    def _peer_row(self, target: ExternalAgentRecord | UUID) -> AgentDirectoryRow:
        if isinstance(target, ExternalAgentRecord):
            return AgentDirectoryRow(uuid=target.uuid, alias=target.alias, label=target.label)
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
        if isinstance(resolved, ExternalAgentRecord):
            status = "running" if resolved.status == "running" else "idling"
        else:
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
        if isinstance(resolved, ExternalAgentRecord):
            _, message = await asyncio.to_thread(self.read_external_last_message, resolved.uuid)
        else:
            host_node = await asyncio.to_thread(self._cluster_host_node, resolved)
            message = await cluster_get_last_message(
                cluster_uuid=resolved,
                host_node=host_node,
                local_node=self.local_node,
                turns=self.turns,
                agent_calls=self.agent_calls,
            )
        return AgentMessageRow(uuid=row.uuid, alias=row.alias, label=row.label, text=message)

    async def get_last_message(self, target: int | str) -> dict[str, object]:
        return (await self.read_peer_message(target)).model_dump(mode="json")

    async def send_message(
        self,
        to: int | str,
        content: str,
        *,
        from_agent_uuid: str | None = None,
        operation_key: str | None = None,
    ) -> dict[str, object]:
        op_key = operation_key or spawn_op_key(self.allocate_uuid, "ext-mcp")
        sender_ext = (
            await asyncio.to_thread(self.resolve_external, from_agent_uuid)
            if from_agent_uuid is not None
            else None
        )
        from_alias: int | None = None if sender_ext is None else sender_ext.alias
        if from_alias is None and from_agent_uuid is not None:
            with suppress(ValueError):
                from_alias = self._cluster_alias_for(UUID(from_agent_uuid))
        principal, payload_json = external_sender_context(sender_ext, from_alias)
        if sender_ext is None and from_agent_uuid is not None:
            principal = f"external:{from_agent_uuid}"
        resolved = await asyncio.to_thread(self.resolve_target, to)
        if resolved is None:
            raise LookupError(f"Unknown agent: {to}")
        row = await asyncio.to_thread(self._peer_row, resolved)
        if isinstance(resolved, ExternalAgentRecord):
            inbox_id = await asyncio.to_thread(
                self._deliver_external_record,
                resolved,
                from_principal=principal,
                from_alias=from_alias,
                content=content,
                operation_key=op_key,
            )
        else:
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
                payload_json=payload_json,
            )
        return {**row.model_dump(mode="json"), "delivered": True, "inbox_id": inbox_id}

    def _resolve_fork_parent(self, fork_from: int | str) -> UUID:
        resolved = self.resolve_target(fork_from)
        if resolved is None:
            raise LookupError(f"Unknown fork_from agent: {fork_from}")
        if isinstance(resolved, UUID):
            return resolved
        raise ValueError("Cannot fork from an external MCP agent")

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
        if isinstance(resolved, ExternalAgentRecord):
            if not message or not message.strip():
                raise ValueError("Provide an interruption message for this agent.")
            inbox_id = await asyncio.to_thread(
                self._deliver_external_record,
                resolved,
                from_principal="system",
                from_alias=None,
                content=message,
                operation_key=operation_key or spawn_op_key(self.allocate_uuid, "ext-int"),
            )
            return {**row.model_dump(mode="json"), "interrupted": False, "inbox_id": inbox_id}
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
) -> tuple[HostExternalMcpBridge, APIRouter]:
    host_db_path = ensure_host_db(state_dir, darwin=darwin)
    hub = EventHub(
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
        external_watch=ExternalWatch(mint_secret()),
    )
    cfg = AuthConfig(
        gateway_token_digest=gateway_token_digest,
        clock=clock,
        mint_secret=mint_secret,
        issuer_url=issuer_url,
    )
    auth = McpAuthService(cfg, bridge)
    hub.on_gone = bridge.delete_subscription
    mcp_service = McpService(bridge, hub=hub, allow_fake_ip_webhooks=allow_fake_ip_webhooks)
    return bridge, create_external_mcp_router(auth, mcp_service, hub)
