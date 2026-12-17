from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

import httpx
from fastapi import APIRouter

from base.agents.incarnation.host_sdk import AgentDirectoryRow
from base.api_contracts.agent_contract import Harness
from base.api_contracts.ask import parse_ask_items
from base.api_contracts.user_delivery import parse_steps_items
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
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
    ensure_host_db,
    host_db_connection,
)
from ..host_db.external_work_steps import next_status_for_work_steps, resolve_work_step_turn_key
from ..peer.agent_calls import AgentPeerCalls
from ..peer.host_status import HostStatusPeer
from .external_host_state import (
    HostScheduleSubscriptionMixin,
    HostSyncMixin,
    cluster_host_node,
    configured_agent_maps,
    external_directory_rows,
    external_sender_context,
    read_cluster_running_inbox,
    resolve_agent_target,
)
from .external_http import (
    ExternalWatch,
    external_roster_rows,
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
from .mcp_ops.external_oauth import HostOAuthMixin, assert_oauth_principal_claim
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
    delivery: AgentMessageDelivery | None = None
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
    memory_http_client: httpx.AsyncClient | None = None
    memory_semantic: SemanticMemory | None = None
    store: ExternalAgentStore = field(default_factory=ExternalAgentStore)
    external_watch: ExternalWatch = field(default_factory=lambda: ExternalWatch("ext-mcp-watch"))
    capabilities: HostCapabilityService = field(init=False)

    def __post_init__(self) -> None:
        self.capabilities = HostCapabilityService(
            open_db=self.open_db,
            clock=self.clock,
            now_iso=self.now_iso,
            local_node=self.local_node,
            agents=self.store,
            engine=self.schedule_engine,
            default_timezone=self.default_timezone,
            routing=CapabilityRouting(self.resolve_target, self._cluster_alias_for),
            memory=MemoryAccess(
                self.memory_root,
                self.memory_search_uri,
                self.memory_semantic,
                self.memory_http_client,
            ),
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

    def _read_cluster_running_inbox(self, agent: UUID) -> tuple[int, int] | None:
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
    ) -> dict[str, object]:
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
        return {
            "delivered": True,
            "kind": "external",
            "host": ext.connected_host,
            "agent_alias": ext.alias,
            "agent_uuid": ext.uuid,
            "inbox_id": item.id,
        }

    def send_from_internal(
        self,
        *,
        from_agent: UUID,
        from_alias: int | None,
        target_alias: int,
        content: str,
        operation_key: str,
    ) -> bool:
        ext = self.resolve_external(target_alias)
        if ext is None:
            return False
        _ = self._deliver_external_record(
            ext,
            from_principal=f"agent:{from_agent}",
            from_alias=from_alias,
            content=content,
            operation_key=operation_key,
        )
        return True

    def read_external_status(self, target_alias: int) -> Literal["running", "idling"] | None:
        ext = self.resolve_external(target_alias)
        return None if ext is None else ("running" if ext.status == "running" else "idling")

    def read_external_last_message(self, target_alias: int) -> tuple[bool, str | None]:
        ext = self.resolve_external(target_alias)
        if ext is None:
            return False, None
        with self.open_db(read_only=True) as conn:
            reply = self.store.read_latest_reply(conn, ext.uuid)
        return True, None if reply is None else reply.content

    def list_external_directory_rows(self) -> tuple[AgentDirectoryRow, ...]:
        with self.open_db(read_only=True) as conn:
            return external_directory_rows(self.store.list_agents(conn), self.clock())

    def list_node_roster(self, *, live: bool) -> list[dict[str, object]]:
        with self.open_db(read_only=True) as conn:
            return external_roster_rows(self.store, conn, live=live)

    def _active_used_aliases(self) -> set[int]:
        dir_only = {e.agent for e in self.configured_agents if e.directory_only}
        agents = (
            {e.agent for e in self.configured_agents}
            | set(self.managed_births)
            | set(self.provider_roster)
        )
        if self.aliases is not None:
            agents.update(self.aliases.by_agent)
        return {
            alias
            for uid in agents - dir_only
            if (alias := self._cluster_alias_for(uid)) is not None
        }

    async def claim_identity(
        self, client_name: str, label: str, harness: str, *, principal: str | None = None
    ) -> dict[str, object]:
        cleaned_label = label.strip()
        if not cleaned_label:
            raise ValueError("claim_identity requires a non-empty label")
        used_aliases = self._active_used_aliases()

        def run() -> ExternalAgentRecord:
            now = self.now_iso()
            with self.open_db() as conn:
                assert_oauth_principal_claim(
                    self.store, conn, principal=principal, client_name=client_name
                )
                rec = self.store.claim_identity(
                    conn,
                    client_name=client_name,
                    label=cleaned_label,
                    harness=harness,
                    connected_host=self.local_node,
                    now=now,
                    allocate_uuid=lambda: str(self.allocate_uuid()),
                    used_aliases=used_aliases,
                )
                if principal and principal.startswith("oauth:"):
                    self.store.bind_principal_identity(
                        conn, principal=principal, agent_uuid=rec.uuid, now=now
                    )
                return rec

        rec = await asyncio.to_thread(run)
        return {
            "alias": rec.alias,
            "uuid": rec.uuid,
            "client_name": rec.client_name,
            "label": rec.label,
            "harness": rec.harness,
            "connected_host": rec.connected_host,
            "status": rec.status,
            "last_seen_at": rec.last_seen_at,
        }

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
                    "from_principal": i.from_principal,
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

    async def list_agents(
        self,
        *,
        display_to_user: bool | None = None,
        query: str | None = None,
        kind: str | None = None,
        host: str | None = None,
        harness: str | None = None,
        status: str | None = None,
        before_alias: int | None = None,
        limit: int = 100,
    ) -> dict[str, object]:
        cfg_labels, cfg_display, _ = configured_agent_maps(self.configured_agents)
        return await asyncio.to_thread(
            collect_agents_page,
            open_db=lambda: self.open_db(read_only=True),
            store=self.store,
            provider_roster=self.provider_roster,
            managed_births=self.managed_births,
            local_node=self.local_node,
            cluster_alias_for=self._cluster_alias_for,
            is_cluster_running=lambda uid: self._read_cluster_running_inbox(uid) is not None,
            configured_labels=cfg_labels,
            configured_display=cfg_display,
            display_to_user=display_to_user,
            query=query,
            kind=kind,
            host=host,
            harness=harness,
            status=status,
            before_alias=before_alias,
            limit=limit,
        )

    async def get_status(self, target: int | str) -> dict[str, object]:
        resolved = await asyncio.to_thread(self.resolve_target, target)
        if isinstance(resolved, ExternalAgentRecord):
            return {
                "kind": "external",
                "alias": resolved.alias,
                "uuid": resolved.uuid,
                "label": resolved.label,
                "harness": resolved.harness,
                "host": resolved.connected_host,
                "status": resolved.status,
                "last_seen_at": resolved.last_seen_at,
            }
        if resolved is None:
            raise LookupError(f"Unknown target agent: {target}")
        host_node = await asyncio.to_thread(self._cluster_host_node, resolved)
        return await cluster_get_status(
            cluster_uuid=resolved,
            host_node=host_node,
            local_node=self.local_node,
            alias=self._cluster_alias_for(resolved),
            read_running=self._read_cluster_running_inbox,
            agent_calls=self.agent_calls,
            local_anchor=next(iter(self.provider_roster), None),
            open_db=lambda: self.open_db(read_only=True),
        )

    async def get_last_message(self, target: int | str) -> dict[str, object]:
        resolved = await asyncio.to_thread(self.resolve_target, target)
        if isinstance(resolved, ExternalAgentRecord):

            def read_ext() -> str | None:
                with self.open_db(read_only=True) as conn:
                    rep = self.store.read_latest_reply(conn, resolved.uuid)
                    return None if rep is None else rep.content

            return {
                "kind": "external",
                "alias": resolved.alias,
                "uuid": resolved.uuid,
                "text": await asyncio.to_thread(read_ext),
            }
        if resolved is None:
            raise LookupError(f"Unknown target agent: {target}")
        host_node = await asyncio.to_thread(self._cluster_host_node, resolved)
        return await cluster_get_last_message(
            cluster_uuid=resolved,
            host_node=host_node,
            local_node=self.local_node,
            alias=self._cluster_alias_for(resolved),
            turns=self.turns,
            agent_calls=self.agent_calls,
            local_anchor=next(iter(self.provider_roster), None),
        )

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
        resolved = await asyncio.to_thread(self.resolve_target, to)
        if isinstance(resolved, ExternalAgentRecord):
            return await asyncio.to_thread(
                self._deliver_external_record,
                resolved,
                from_principal=principal,
                from_alias=from_alias,
                content=content,
                operation_key=op_key,
            )
        if resolved is None:
            raise LookupError(f"Unknown target agent: {to}")
        host_node = await asyncio.to_thread(self._cluster_host_node, resolved)
        return await cluster_send_message(
            writes=self.writes,
            host_deliver=self.host_deliver,
            delivery=self.delivery,
            local_anchor=next(iter(self.provider_roster), None),
            local_node=self.local_node,
            cluster_uuid=resolved,
            host_node=host_node,
            alias=self._cluster_alias_for(resolved),
            principal=principal,
            op_key=op_key,
            content=content,
            payload_json=payload_json,
        )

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
        return await cluster_spawn_agent(
            births=self.birth_service,
            params=params,
            spawner=await asyncio.to_thread(self.resolve_external, spawner),
            local_node=self.local_node,
            provider_roster=self.provider_roster,
            agent_calls=self.agent_calls,
            cluster_alias_for=self._cluster_alias_for,
            resolve_fork_parent=self._resolve_fork_parent,
        )

    async def interrupt_agent(
        self, target: int | str, *, message: str | None = None, operation_key: str | None = None
    ) -> dict[str, object]:
        resolved = await asyncio.to_thread(self.resolve_target, target)
        if isinstance(resolved, UUID):
            host_node = await asyncio.to_thread(self._cluster_host_node, resolved)
            return await cluster_interrupt_agent(
                writes=self.writes,
                turns=self.turns,
                cluster_uuid=resolved,
                host_node=host_node,
                local_node=self.local_node,
                alias=self._cluster_alias_for(resolved),
                read_running=self._read_cluster_running_inbox,
                allocate_op_key=lambda: spawn_op_key(self.allocate_uuid, "ext-int"),
                agent_calls=self.agent_calls,
                local_anchor=next(iter(self.provider_roster), None),
                message=message,
                operation_key=operation_key,
            )
        raise LookupError(f"Unknown cluster agent: {target}")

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
    delivery: AgentMessageDelivery | None = None,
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
    host_db_path = ensure_host_db(state_dir, darwin=darwin, applied_at=format_utc(clock()))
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
        delivery=delivery,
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
