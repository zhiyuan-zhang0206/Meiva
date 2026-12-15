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

from base.agents.incarnation.owner_sdk import AgentDirectoryRow
from base.api_contracts.agent_contract import Harness
from base.api_contracts.ask import parse_ask_items
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.external_mcp import (
    AuthConfig,
    EventHub,
    McpAuthService,
    McpService,
    SubscriptionTarget,
    create_external_mcp_router,
)

from ..birth import ManagedBirthService
from ..config import ManagedBirthFacts
from ..host_db import (
    ExternalAgentRecord,
    ExternalAgentStore,
    ExternalScheduleStore,
    WorkStepInput,
    ensure_host_db,
    host_db_connection,
)
from ..peer.agent_calls import AgentPeerCalls
from ..peer.owner_status import LiveOwnerStatusPeer
from .external_host_state import (
    HostOAuthMixin,
    HostScheduleSubscriptionMixin,
    cluster_owner_node,
    read_cluster_running_inbox,
    resolve_cluster_uuid,
    sync_update_external_label,
)
from .external_http import (
    ExternalWatch,
    external_roster_rows,
    format_utc,
)
from .external_mcp_ops import (
    cluster_get_last_message,
    cluster_get_status,
    cluster_interrupt_agent,
    cluster_send_message_sync,
    cluster_spawn_agent,
    collect_agents_page,
    list_machines_snapshot,
    memory_read_safe,
)
from .external_mcp_ops import (
    memory_search as ops_memory_search,
)


def _spawn_op_key(allocate_uuid: Callable[[], UUID], prefix: str) -> str:
    return f"{prefix}:{allocate_uuid()}"


def _parse_work_step_inputs(steps: Sequence[Mapping[str, object]]) -> list[WorkStepInput]:
    out: list[WorkStepInput] = []
    for raw in steps:
        pending = raw.get("activity_pending")
        out.append(
            WorkStepInput(
                item_id=str(raw["item_id"]),
                kind=str(raw["kind"]),
                payload=str(raw["payload"]),
                source=str(raw["source"]) if isinstance(raw.get("source"), str) else None,
                created_at=(
                    str(raw["created_at"]) if isinstance(raw.get("created_at"), str) else None
                ),
                started_at=(
                    str(raw["started_at"]) if isinstance(raw.get("started_at"), str) else None
                ),
                ended_at=str(raw["ended_at"]) if isinstance(raw.get("ended_at"), str) else None,
                activity_pending=pending if isinstance(pending, bool) else None,
            )
        )
    return out


@dataclass(slots=True)
class HostExternalMcpBridge(HostOAuthMixin, HostScheduleSubscriptionMixin):
    host_db_path: Path
    local_node: str
    darwin: bool
    clock: Callable[[], datetime]
    allocate_uuid: Callable[[], UUID]
    hub: EventHub
    writes: OwnerLocalWrites
    provider_roster: Mapping[UUID, Harness]
    aliases: LegacyAgentAliases | None
    turns: OwnerTurnExecutor
    birth_service: ManagedBirthService | None = None
    loop: asyncio.AbstractEventLoop | None = None
    delivery: AgentMessageDelivery | None = None
    agent_calls: AgentPeerCalls | None = None
    peer_status: LiveOwnerStatusPeer | None = None
    managed_births: Mapping[UUID, ManagedBirthFacts] = field(
        default_factory=dict[UUID, ManagedBirthFacts]
    )
    available_harnesses: tuple[str, ...] = ("meiva", "claude_code", "codex", "antigravity")
    memory_root: Path | None = None
    memory_search_uri: str | None = None
    memory_http_client: httpx.AsyncClient | None = None
    store: ExternalAgentStore = field(default_factory=ExternalAgentStore)
    schedule_store: ExternalScheduleStore = field(default_factory=ExternalScheduleStore)
    external_watch: ExternalWatch = field(default_factory=lambda: ExternalWatch("ext-mcp-watch"))

    def now_iso(self) -> str:
        return format_utc(self.clock())

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]:
        return host_db_connection(self.host_db_path, read_only=read_only, darwin=self.darwin)

    def _open(self, *, read_only: bool = False) -> AbstractContextManager[Connection]:
        return self.open_db(read_only=read_only)

    def resolve_external(self, target: int | str) -> ExternalAgentRecord | None:
        with self._open(read_only=True) as conn:
            if isinstance(target, int):
                return self.store.get_by_alias(conn, target)
            return self.store.get_by_uuid(conn, target)

    def _require_external(self, agent_alias: int) -> ExternalAgentRecord:
        ext = self.resolve_external(agent_alias)
        if ext is None:
            raise LookupError(f"Unknown external agent alias: {agent_alias}")
        return ext

    def _resolve_cluster_uuid(self, target: int | str) -> UUID | None:
        return resolve_cluster_uuid(
            target,
            provider_roster=self.provider_roster,
            aliases=self.aliases,
            birth_service=self.birth_service,
            writes=self.writes,
            open_db=lambda: self._open(read_only=True),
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

    def _local_cluster_anchor(self) -> UUID | None:
        return next(iter(self.provider_roster), None)

    def _read_cluster_running_inbox(self, agent: UUID) -> tuple[int, int] | None:
        return read_cluster_running_inbox(self.writes, agent)

    def _cluster_owner_node(self, cluster_uuid: UUID) -> str | None:
        return cluster_owner_node(self.writes, lambda: self._open(read_only=True), cluster_uuid)

    def list_targets_for(self, agent_uuid: str) -> tuple[SubscriptionTarget, ...]:
        with self._open(read_only=True) as conn:
            subs = (
                *self.store.list_subscriptions(conn, agent_uuid=agent_uuid),
                *self.store.list_subscriptions(conn, agent_uuid="*"),
            )
        return tuple(
            SubscriptionTarget(
                id=s.id,
                agent_uuid=s.agent_uuid,
                event_types=s.event_types,
                delivery_mode=s.delivery_mode,
                webhook_url=s.webhook_url,
                hmac_secret=s.hmac_secret,
            )
            for s in subs
        )

    def _publish_event(self, event_type: str, agent_uuid: str, payload: dict[str, object]) -> None:
        targets = self.list_targets_for(agent_uuid)
        if self.loop is not None and self.loop.is_running():
            _ = self.loop.call_soon_threadsafe(
                self.hub.queue_webhook_publish, event_type, agent_uuid, payload, targets
            )
        else:
            _ = self.hub.record_event(event_type, agent_uuid, payload)

    def _deliver_external_sync(
        self,
        target: int | str,
        *,
        from_principal: str,
        from_alias: int | None,
        content: str,
        operation_key: str,
    ) -> dict[str, object] | None:
        ext = self.resolve_external(target)
        if ext is None:
            return None
        with self._open() as conn:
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
                },
            )
            with suppress(ValueError):
                self.external_watch.publish(UUID(ext.uuid))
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
        return (
            self._deliver_external_sync(
                target_alias,
                from_principal=f"agent:{from_agent}",
                from_alias=from_alias,
                content=content,
                operation_key=operation_key,
            )
            is not None
        )

    def read_external_status(self, target_alias: int) -> Literal["running", "idling"] | None:
        ext = self.resolve_external(target_alias)
        return None if ext is None else ("running" if ext.status == "running" else "idling")

    def read_external_last_message(self, target_alias: int) -> tuple[bool, str | None]:
        ext = self.resolve_external(target_alias)
        if ext is None:
            return False, None
        with self._open(read_only=True) as conn:
            reply = self.store.read_latest_reply(conn, ext.uuid)
        return True, None if reply is None else reply.content

    def list_external_directory_rows(self) -> tuple[AgentDirectoryRow, ...]:
        now = self.clock()
        with self._open(read_only=True) as conn:
            ext_list = self.store.list_agents(conn)
        rows: list[AgentDirectoryRow] = []
        for ext in ext_list:
            try:
                last_dt = datetime.fromisoformat(ext.last_seen_at.replace("Z", "+00:00"))
            except ValueError:
                last_dt = now
            rows.append(
                AgentDirectoryRow(
                    agent_id=ext.alias,
                    label=ext.label,
                    status="running" if ext.status == "running" else "idling",
                    spawner=ext.harness,
                    machine=ext.connected_host,
                    last_active_at=last_dt,
                    display_to_user=True,
                )
            )
        return tuple(rows)

    def list_node_roster(self, *, live: bool) -> list[dict[str, object]]:
        with self._open(read_only=True) as conn:
            return external_roster_rows(self.store, conn, live=live)

    async def claim_identity(
        self, client_name: str, label: str | None, harness: str
    ) -> dict[str, object]:
        def run() -> ExternalAgentRecord:
            with self._open() as conn:
                return self.store.claim_identity(
                    conn,
                    client_name=client_name,
                    label=label,
                    harness=harness,
                    connected_host=self.local_node,
                    now=self.now_iso(),
                    allocate_uuid=lambda: str(self.allocate_uuid()),
                )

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

    async def set_label(self, agent_alias: int, label: str) -> dict[str, object]:
        def run() -> ExternalAgentRecord:
            ext = self._require_external(agent_alias)
            with self._open() as conn:
                return sync_update_external_label(conn, self.store, ext.uuid, label, self.now_iso())

        updated = await asyncio.to_thread(run)
        return {"agent_alias": updated.alias, "agent_uuid": updated.uuid, "label": updated.label}

    async def get_inbox(
        self, agent_alias: int, *, unread_only: bool, after_id: int, limit: int
    ) -> list[dict[str, object]]:
        def run() -> list[dict[str, object]]:
            ext = self._require_external(agent_alias)
            with self._open(read_only=True) as conn:
                items = self.store.read_inbox(
                    conn, ext.uuid, unread_only=unread_only, after_id=after_id, limit=limit
                )
            return [
                {
                    "id": i.id,
                    "from_principal": i.from_principal,
                    "from_alias": i.from_alias,
                    "content": i.content,
                    "operation_key": i.operation_key,
                    "created_at": i.created_at,
                    "acked_at": i.acked_at,
                }
                for i in items
            ]

        return await asyncio.to_thread(run)

    async def ack_inbox(self, agent_alias: int, inbox_ids: Sequence[int]) -> int:
        def run() -> tuple[str, int]:
            ext = self._require_external(agent_alias)
            with self._open() as conn:
                return ext.uuid, self.store.ack_inbox(conn, ext.uuid, inbox_ids, now=self.now_iso())

        agent_uuid, acked = await asyncio.to_thread(run)
        if acked > 0:
            with suppress(ValueError):
                self.external_watch.publish(UUID(agent_uuid))
        return acked

    async def display_to_user(
        self,
        agent_alias: int,
        content: str,
        *,
        suggestions: Sequence[str] | None = None,
        inbox_id: int | None = None,
        operation_key: str | None = None,
    ) -> dict[str, object]:
        def run() -> tuple[ExternalAgentRecord, dict[str, object]]:
            ext = self._require_external(agent_alias)
            reply_key = operation_key or _spawn_op_key(self.allocate_uuid, "ext-display")
            with self._open() as conn:
                reply = self.store.display_to_user(
                    conn,
                    agent_uuid=ext.uuid,
                    content=content,
                    suggestions=tuple(suggestions or ()),
                    inbox_id=inbox_id,
                    reply_key=reply_key,
                    now=self.now_iso(),
                )
            return ext, {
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

        ext, wire = await asyncio.to_thread(run)
        targets = await asyncio.to_thread(self.list_targets_for, ext.uuid)
        _ = await self.hub.publish("agent_reply", ext.uuid, wire, targets)
        with suppress(ValueError):
            self.external_watch.publish(UUID(ext.uuid))
        return wire

    async def ask(
        self,
        agent_alias: int,
        questions: Sequence[Mapping[str, object]],
        *,
        operation_key: str | None = None,
    ) -> dict[str, object]:
        batch = parse_ask_items(list(questions))

        def run() -> tuple[ExternalAgentRecord, list[int], str]:
            ext = self._require_external(agent_alias)
            op_key = operation_key or _spawn_op_key(self.allocate_uuid, "ext-ask")
            with self._open() as conn:
                res = self.store.ask_questions(
                    conn, agent_uuid=ext.uuid, body=batch, operation_key=op_key, now=self.clock()
                )
            return ext, res.ids, op_key

        ext, ids, op_key = await asyncio.to_thread(run)
        with suppress(ValueError):
            self.external_watch.publish(UUID(ext.uuid))
        return {
            "agent_alias": ext.alias,
            "agent_uuid": ext.uuid,
            "question_ids": ids,
            "operation_key": op_key,
        }

    async def close_question(self, agent_alias: int, question_id: int) -> dict[str, object]:
        def run() -> ExternalAgentRecord:
            ext = self._require_external(agent_alias)
            with self._open() as conn:
                self.store.close_question(
                    conn, agent_uuid=ext.uuid, question_id=question_id, now=self.now_iso()
                )
            return ext

        ext = await asyncio.to_thread(run)
        with suppress(ValueError):
            self.external_watch.publish(UUID(ext.uuid))
        return {
            "agent_alias": ext.alias,
            "agent_uuid": ext.uuid,
            "question_id": question_id,
            "closed": True,
        }

    async def list_open_questions(self, agent_alias: int) -> list[dict[str, object]]:
        def run() -> list[dict[str, object]]:
            ext = self._require_external(agent_alias)
            with self._open(read_only=True) as conn:
                return [
                    q.model_dump(mode="json")
                    for q in self.store.list_open_questions(conn, ext.uuid)
                ]

        return await asyncio.to_thread(run)

    def _resolve_self_or_target(self, agent: int | str | None) -> ExternalAgentRecord:
        if agent is None or agent == "self":
            with self._open(read_only=True) as conn:
                agents = self.store.list_agents(conn)
            if len(agents) == 1:
                return agents[0]
            raise LookupError(
                "External agent identity is ambiguous or missing; pass agent_alias or agent_id"
            )
        ext = self.resolve_external(agent)
        if ext is None:
            raise LookupError(f"Unknown external agent: {agent}")
        return ext

    async def report_work_steps(
        self,
        agent: int | str | None,
        steps: Sequence[Mapping[str, object]],
        *,
        turn_key: str | None = None,
        inbox_id: int | None = None,
        display_id: int | None = None,
    ) -> dict[str, object]:
        resolved_turn_key = (
            turn_key.strip()
            if turn_key and turn_key.strip()
            else (
                f"inbox:{inbox_id}"
                if inbox_id is not None
                else (f"display:{display_id}" if display_id is not None else None)
            )
        )
        if resolved_turn_key is None:
            raise ValueError("report_work_steps requires turn_key, inbox_id, or display_id")
        parsed_steps = _parse_work_step_inputs(steps)

        def run() -> tuple[ExternalAgentRecord, int]:
            ext = self._resolve_self_or_target(agent)
            with self._open() as conn:
                stored = self.store.upsert_work_steps(
                    conn,
                    agent_uuid=ext.uuid,
                    turn_key=resolved_turn_key,
                    steps=parsed_steps,
                    inbox_id=inbox_id,
                    display_id=display_id,
                    now=self.now_iso(),
                )
            return ext, len(stored)

        ext, upserted = await asyncio.to_thread(run)
        with suppress(ValueError):
            self.external_watch.publish(UUID(ext.uuid))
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
        return await asyncio.to_thread(
            collect_agents_page,
            open_db=lambda: self._open(read_only=True),
            store=self.store,
            provider_roster=self.provider_roster,
            managed_births=self.managed_births,
            local_node=self.local_node,
            cluster_alias_for=self._cluster_alias_for,
            is_cluster_running=lambda uid: self._read_cluster_running_inbox(uid) is not None,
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
        ext = await asyncio.to_thread(self.resolve_external, target)
        if ext is not None:
            return {
                "kind": "external",
                "alias": ext.alias,
                "uuid": ext.uuid,
                "label": ext.label,
                "harness": ext.harness,
                "host": ext.connected_host,
                "status": ext.status,
                "last_seen_at": ext.last_seen_at,
            }
        cluster_uuid = await asyncio.to_thread(self._resolve_cluster_uuid, target)
        if cluster_uuid is None:
            raise LookupError(f"Unknown target agent: {target}")
        owner_node = await asyncio.to_thread(self._cluster_owner_node, cluster_uuid)
        return await cluster_get_status(
            cluster_uuid=cluster_uuid,
            owner_node=owner_node,
            local_node=self.local_node,
            alias=self._cluster_alias_for(cluster_uuid),
            read_running=self._read_cluster_running_inbox,
            agent_calls=self.agent_calls,
            local_anchor=self._local_cluster_anchor(),
            open_db=lambda: self._open(read_only=True),
        )

    async def get_last_message(self, target: int | str) -> dict[str, object]:
        ext = await asyncio.to_thread(self.resolve_external, target)
        if ext is not None:

            def read_ext() -> str | None:
                with self._open(read_only=True) as conn:
                    rep = self.store.read_latest_reply(conn, ext.uuid)
                    return None if rep is None else rep.content

            return {
                "kind": "external",
                "alias": ext.alias,
                "uuid": ext.uuid,
                "text": await asyncio.to_thread(read_ext),
            }
        cluster_uuid = await asyncio.to_thread(self._resolve_cluster_uuid, target)
        if cluster_uuid is None:
            raise LookupError(f"Unknown target agent: {target}")
        owner_node = await asyncio.to_thread(self._cluster_owner_node, cluster_uuid)
        return await cluster_get_last_message(
            cluster_uuid=cluster_uuid,
            owner_node=owner_node,
            local_node=self.local_node,
            alias=self._cluster_alias_for(cluster_uuid),
            turns=self.turns,
            agent_calls=self.agent_calls,
            local_anchor=self._local_cluster_anchor(),
        )

    async def send_message(
        self, to: int | str, content: str, *, from_alias: int | None, operation_key: str | None
    ) -> dict[str, object]:
        op_key = operation_key or _spawn_op_key(self.allocate_uuid, "ext-mcp")
        principal = f"external:{from_alias}" if from_alias is not None else "external:mcp"
        ext_res = await asyncio.to_thread(
            self._deliver_external_sync,
            to,
            from_principal=principal,
            from_alias=from_alias,
            content=content,
            operation_key=op_key,
        )
        if ext_res is not None:
            return ext_res
        cluster_uuid = await asyncio.to_thread(self._resolve_cluster_uuid, to)
        if cluster_uuid is None:
            raise LookupError(f"Unknown target agent: {to}")
        return await asyncio.to_thread(
            cluster_send_message_sync,
            writes=self.writes,
            delivery=self.delivery,
            local_anchor=self._local_cluster_anchor(),
            local_node=self.local_node,
            cluster_uuid=cluster_uuid,
            owner_node=self._cluster_owner_node(cluster_uuid),
            alias=self._cluster_alias_for(cluster_uuid),
            principal=principal,
            op_key=op_key,
            content=content,
        )

    def _resolve_fork_parent(self, fork_from: int | str) -> UUID:
        if self.resolve_external(fork_from) is not None:
            raise ValueError("Cannot fork from an external MCP agent")
        parent_uuid = self._resolve_cluster_uuid(fork_from)
        if parent_uuid is None:
            raise LookupError(f"Unknown fork_from agent: {fork_from}")
        return parent_uuid

    async def spawn_agent(self, params: Mapping[str, object]) -> dict[str, object]:
        if self.birth_service is None:
            raise RuntimeError("Agent spawning is not configured on this host")
        return await cluster_spawn_agent(
            births=self.birth_service,
            params=params,
            local_node=self.local_node,
            provider_roster=self.provider_roster,
            agent_calls=self.agent_calls,
            local_anchor=self._local_cluster_anchor(),
            cluster_alias_for=self._cluster_alias_for,
            resolve_fork_parent=self._resolve_fork_parent,
        )

    async def interrupt_agent(
        self, target: int | str, *, message: str | None = None, operation_key: str | None = None
    ) -> dict[str, object]:
        cluster_uuid = await asyncio.to_thread(self._resolve_cluster_uuid, target)
        if cluster_uuid is None:
            raise LookupError(f"Unknown cluster agent: {target}")
        owner_node = await asyncio.to_thread(self._cluster_owner_node, cluster_uuid)
        return await cluster_interrupt_agent(
            writes=self.writes,
            turns=self.turns,
            cluster_uuid=cluster_uuid,
            owner_node=owner_node,
            local_node=self.local_node,
            alias=self._cluster_alias_for(cluster_uuid),
            read_running=self._read_cluster_running_inbox,
            allocate_op_key=lambda: _spawn_op_key(self.allocate_uuid, "ext-int"),
            agent_calls=self.agent_calls,
            local_anchor=self._local_cluster_anchor(),
            message=message,
            operation_key=operation_key,
        )

    async def list_machines(self) -> list[dict[str, object]]:
        return await list_machines_snapshot(
            writes=self.writes,
            open_db=lambda: self._open(read_only=True),
            local_node=self.local_node,
            available_harnesses=self.available_harnesses,
            peer_status=self.peer_status,
        )

    async def memory_search(self, query: str, *, k: int = 5) -> list[dict[str, object]]:
        return await ops_memory_search(
            self.memory_root,
            self.memory_search_uri,
            query,
            k=k,
            http_client=self.memory_http_client,
        )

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
    writes: OwnerLocalWrites,
    provider_roster: Mapping[UUID, Harness],
    aliases: LegacyAgentAliases | None,
    turns: OwnerTurnExecutor,
    birth_service: ManagedBirthService | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
    issuer_url: str | None = None,
    delivery: AgentMessageDelivery | None = None,
    agent_calls: AgentPeerCalls | None = None,
    peer_status: LiveOwnerStatusPeer | None = None,
    managed_births: Mapping[UUID, ManagedBirthFacts] | None = None,
    available_harnesses: tuple[str, ...] = ("meiva", "claude_code", "codex", "antigravity"),
    memory_root: Path | None = None,
    memory_search_uri: str | None = None,
) -> tuple[HostExternalMcpBridge, APIRouter]:
    host_db_path = ensure_host_db(state_dir, darwin=darwin, applied_at=format_utc(clock()))
    hub = EventHub(clock=clock)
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
        birth_service=birth_service,
        loop=loop,
        delivery=delivery,
        agent_calls=agent_calls,
        peer_status=peer_status,
        managed_births={} if managed_births is None else managed_births,
        available_harnesses=available_harnesses,
        memory_root=memory_root,
        memory_search_uri=memory_search_uri,
        external_watch=ExternalWatch(mint_secret()),
    )
    auth = McpAuthService(
        AuthConfig(
            gateway_token_digest=gateway_token_digest,
            clock=clock,
            mint_secret=mint_secret,
            issuer_url=issuer_url,
        ),
        bridge,
    )
    mcp_service = McpService(bridge)
    return bridge, create_external_mcp_router(auth, mcp_service, hub)
