from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection, OperationalError
from typing import Literal
from uuid import UUID

from fastapi import APIRouter

from base.agents.inbox.owner_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.incarnation.owner_sdk import AgentDirectoryRow, SpawnAgent
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.external_mcp import (
    AuthConfig,
    EventHub,
    McpAuthService,
    McpService,
    OAuthClientInfo,
    SubscriptionTarget,
    create_external_mcp_router,
)

from ..birth import ManagedBirthService
from ..host_db import (
    ExternalAgentRecord,
    ExternalAgentStore,
    ensure_host_db,
    host_db_connection,
    read_cluster_agent_summaries,
)

_log = logging.getLogger(__name__)


def _format_utc(now: datetime) -> str:
    return now.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _spawn_op_key(allocate_uuid: Callable[[], UUID], prefix: str) -> str:
    return f"{prefix}:{allocate_uuid()}"


def _to_target(
    sub_id: str,
    agent_uuid: str,
    event_types: tuple[str, ...],
    delivery_mode: str,
    webhook_url: str | None,
    hmac_secret: str | None,
) -> SubscriptionTarget:
    return SubscriptionTarget(
        id=sub_id,
        agent_uuid=agent_uuid,
        event_types=event_types,
        delivery_mode=delivery_mode,
        webhook_url=webhook_url,
        hmac_secret=hmac_secret,
    )


@dataclass(slots=True)
class HostExternalMcpBridge:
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
    store: ExternalAgentStore = field(default_factory=ExternalAgentStore)

    def _now_iso(self) -> str:
        return _format_utc(self.clock())

    def _open(self, *, read_only: bool = False) -> AbstractContextManager[Connection]:
        return host_db_connection(self.host_db_path, read_only=read_only, darwin=self.darwin)

    def register_client(
        self, client_id: str, client_name: str, redirect_uris: tuple[str, ...], now: str
    ) -> OAuthClientInfo:
        with self._open() as conn:
            rec = self.store.register_oauth_client(
                conn,
                client_id=client_id,
                client_name=client_name,
                redirect_uris=redirect_uris,
                now=now,
            )
            return OAuthClientInfo(
                client_id=rec.client_id,
                client_name=rec.client_name,
                redirect_uris=rec.redirect_uris,
            )

    def get_client(self, client_id: str) -> OAuthClientInfo | None:
        with self._open(read_only=True) as conn:
            rec = self.store.get_oauth_client(conn, client_id)
            if rec is None:
                return None
            return OAuthClientInfo(
                client_id=rec.client_id,
                client_name=rec.client_name,
                redirect_uris=rec.redirect_uris,
            )

    def issue_auth_code(
        self,
        *,
        code_hash: str,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str,
        scope: str,
        expires_at: float,
    ) -> None:
        with self._open() as conn:
            self.store.issue_auth_code(
                conn,
                code_hash=code_hash,
                client_id=client_id,
                redirect_uri=redirect_uri,
                code_challenge=code_challenge,
                code_challenge_method=code_challenge_method,
                scope=scope,
                expires_at=expires_at,
            )

    def consume_auth_code(
        self, *, code_hash: str, client_id: str, redirect_uri: str, now_ts: float
    ) -> tuple[str, str, str] | None:
        with self._open() as conn:
            return self.store.consume_auth_code(
                conn,
                code_hash=code_hash,
                client_id=client_id,
                redirect_uri=redirect_uri,
                now_ts=now_ts,
            )

    def store_token(
        self,
        *,
        token_hash: str,
        token_kind: str,
        client_id: str,
        scope: str,
        expires_at: float,
        now: str,
    ) -> None:
        with self._open() as conn:
            self.store.store_token(
                conn,
                token_hash=token_hash,
                token_kind=token_kind,
                client_id=client_id,
                scope=scope,
                expires_at=expires_at,
                now=now,
            )

    def verify_token(
        self, *, token_hash: str, token_kind: str, now_ts: float
    ) -> tuple[str, str] | None:
        with self._open(read_only=True) as conn:
            return self.store.verify_token(
                conn, token_hash=token_hash, token_kind=token_kind, now_ts=now_ts
            )

    def revoke_token(self, *, token_hash: str) -> None:
        with self._open() as conn:
            self.store.revoke_token(conn, token_hash=token_hash)

    def _resolve_external(self, target: int | str) -> ExternalAgentRecord | None:
        with self._open(read_only=True) as conn:
            if isinstance(target, int):
                return self.store.get_by_alias(conn, target)
            return self.store.get_by_uuid(conn, target)

    def _resolve_cluster_uuid(self, target: int | str) -> UUID | None:
        if isinstance(target, str):
            try:
                return UUID(target)
            except ValueError:
                return None
        if self.aliases is not None:
            found = self.aliases.by_alias.get(target)
            if found is not None:
                return found
        if self.birth_service is not None:
            return self.birth_service.lookup(target)
        return None

    def _cluster_alias_for(self, agent: UUID) -> int | None:
        if self.aliases is not None:
            found = self.aliases.by_agent.get(agent)
            if found is not None:
                return found
        if self.birth_service is not None:
            return self.birth_service.number(agent)
        return None

    def _read_cluster_running_inbox(self, agent: UUID) -> tuple[int, int] | None:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, state):
            if not state.writable:
                return None
            try:
                row = object_of(
                    conn.execute(
                        "SELECT inbox_id FROM owner_turns WHERE status = 'running' ORDER BY inbox_id DESC LIMIT 1"
                    ).fetchone
                )
            except OperationalError:
                return None
            if (
                isinstance(row, tuple)
                and row
                and isinstance(row[0], int)
                and not isinstance(row[0], bool)
            ):
                return row[0], state.placement.generation
            return None

    def _list_targets_for(self, agent_uuid: str) -> tuple[SubscriptionTarget, ...]:
        with self._open(read_only=True) as conn:
            subs = self.store.list_subscriptions(conn, agent_uuid=agent_uuid)
            wildcard = self.store.list_subscriptions(conn, agent_uuid="*")
        all_subs = (*subs, *wildcard)
        return tuple(
            _to_target(
                s.id, s.agent_uuid, s.event_types, s.delivery_mode, s.webhook_url, s.hmac_secret
            )
            for s in all_subs
        )

    def _deliver_external_sync(
        self,
        target: int | str,
        *,
        from_principal: str,
        from_alias: int | None,
        content: str,
        operation_key: str,
    ) -> dict[str, object] | None:
        ext = self._resolve_external(target)
        if ext is None:
            return None
        now = self._now_iso()
        with self._open() as conn:
            item, created = self.store.enqueue_inbox(
                conn,
                agent_uuid=ext.uuid,
                from_principal=from_principal,
                from_alias=from_alias,
                content=content,
                operation_key=operation_key,
                now=now,
            )
        if created:
            payload: dict[str, object] = {
                "inbox_id": item.id,
                "agent_alias": ext.alias,
                "from_principal": from_principal,
                "from_alias": from_alias,
                "content": content,
                "operation_key": operation_key,
            }
            targets = self._list_targets_for(ext.uuid)
            if self.loop is not None and self.loop.is_running():
                _ = self.loop.call_soon_threadsafe(
                    self.hub.queue_webhook_publish,
                    "inbox_message",
                    ext.uuid,
                    payload,
                    targets,
                )
            else:
                _ = self.hub.record_event("inbox_message", ext.uuid, payload)
        return {
            "delivered": True,
            "kind": "external",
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
        res = self._deliver_external_sync(
            target_alias,
            from_principal=f"agent:{from_agent}",
            from_alias=from_alias,
            content=content,
            operation_key=operation_key,
        )
        return res is not None

    def read_external_status(self, target_alias: int) -> Literal["running", "idling"] | None:
        ext = self._resolve_external(target_alias)
        if ext is None:
            return None
        return "running" if ext.status == "running" else "idling"

    def read_external_last_message(self, target_alias: int) -> tuple[bool, str | None]:
        ext = self._resolve_external(target_alias)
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
                    now=self._now_iso(),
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

    async def get_inbox(
        self, agent_alias: int, *, unread_only: bool, after_id: int, limit: int
    ) -> list[dict[str, object]]:
        def run() -> list[dict[str, object]]:
            ext = self._resolve_external(agent_alias)
            if ext is None:
                raise LookupError(f"Unknown external agent alias: {agent_alias}")
            with self._open(read_only=True) as conn:
                items = self.store.read_inbox(
                    conn, ext.uuid, unread_only=unread_only, after_id=after_id, limit=limit
                )
            return [
                {
                    "id": item.id,
                    "from_principal": item.from_principal,
                    "from_alias": item.from_alias,
                    "content": item.content,
                    "operation_key": item.operation_key,
                    "created_at": item.created_at,
                    "acked_at": item.acked_at,
                }
                for item in items
            ]

        return await asyncio.to_thread(run)

    async def ack_inbox(self, agent_alias: int, inbox_ids: Sequence[int]) -> int:
        def run() -> int:
            ext = self._resolve_external(agent_alias)
            if ext is None:
                raise LookupError(f"Unknown external agent alias: {agent_alias}")
            with self._open() as conn:
                return self.store.ack_inbox(conn, ext.uuid, inbox_ids, now=self._now_iso())

        return await asyncio.to_thread(run)

    async def post_reply(
        self, agent_alias: int, content: str, inbox_id: int | None
    ) -> dict[str, object]:
        def run() -> tuple[ExternalAgentRecord, dict[str, object]]:
            ext = self._resolve_external(agent_alias)
            if ext is None:
                raise LookupError(f"Unknown external agent alias: {agent_alias}")
            reply_key = _spawn_op_key(self.allocate_uuid, "ext-reply")
            with self._open() as conn:
                reply = self.store.post_reply(
                    conn,
                    agent_uuid=ext.uuid,
                    inbox_id=inbox_id,
                    content=content,
                    reply_key=reply_key,
                    now=self._now_iso(),
                )
            return ext, {
                "id": reply.id,
                "agent_alias": ext.alias,
                "agent_uuid": ext.uuid,
                "inbox_id": reply.inbox_id,
                "content": reply.content,
                "created_at": reply.created_at,
            }

        ext, wire = await asyncio.to_thread(run)
        targets = await asyncio.to_thread(self._list_targets_for, ext.uuid)
        _ = await self.hub.publish("agent_reply", ext.uuid, wire, targets)
        return wire

    async def list_agents(self) -> list[dict[str, object]]:
        def run() -> list[dict[str, object]]:
            rows: list[dict[str, object]] = []
            seen_uuids: set[str] = set()
            for agent_uuid, harness in self.provider_roster.items():
                alias = self._cluster_alias_for(agent_uuid)
                running = self._read_cluster_running_inbox(agent_uuid) is not None
                uid_str = str(agent_uuid)
                seen_uuids.add(uid_str)
                rows.append(
                    {
                        "kind": "cluster",
                        "alias": alias,
                        "uuid": uid_str,
                        "harness": harness.value,
                        "host": self.local_node,
                        "status": "running" if running else "idling",
                    }
                )
            with self._open(read_only=True) as conn:
                for summary in read_cluster_agent_summaries(conn):
                    if summary.agent_uuid in seen_uuids:
                        continue
                    seen_uuids.add(summary.agent_uuid)
                    rows.append(
                        {
                            "kind": "cluster",
                            "alias": summary.agent_id,
                            "uuid": summary.agent_uuid,
                            "label": summary.name,
                            "harness": summary.harness,
                            "model": summary.model,
                            "host": summary.host,
                            "status": summary.status,
                        }
                    )
                for ext in self.store.list_agents(conn):
                    rows.append(
                        {
                            "kind": "external",
                            "alias": ext.alias,
                            "uuid": ext.uuid,
                            "client_name": ext.client_name,
                            "label": ext.label,
                            "harness": ext.harness,
                            "host": ext.connected_host,
                            "status": ext.status,
                            "last_seen_at": ext.last_seen_at,
                        }
                    )
            return rows

        return await asyncio.to_thread(run)

    async def get_status(self, target: int | str) -> dict[str, object]:
        ext = await asyncio.to_thread(self._resolve_external, target)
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
        cluster_uuid = self._resolve_cluster_uuid(target)
        if cluster_uuid is None:
            raise LookupError(f"Unknown target agent: {target}")
        running = await asyncio.to_thread(self._read_cluster_running_inbox, cluster_uuid)
        return {
            "kind": "cluster",
            "alias": self._cluster_alias_for(cluster_uuid),
            "uuid": str(cluster_uuid),
            "host": self.local_node,
            "status": "running" if running is not None else "idling",
        }

    async def get_last_message(self, target: int | str) -> dict[str, object]:
        ext = await asyncio.to_thread(self._resolve_external, target)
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
        cluster_uuid = self._resolve_cluster_uuid(target)
        if cluster_uuid is None:
            raise LookupError(f"Unknown target agent: {target}")
        text = await self.turns.read_latest_reply(
            cluster_uuid, authorize=lambda _trust, _state: None
        )
        return {
            "kind": "cluster",
            "alias": self._cluster_alias_for(cluster_uuid),
            "uuid": str(cluster_uuid),
            "text": text,
        }

    async def send_message(
        self,
        to: int | str,
        content: str,
        *,
        from_alias: int | None,
        operation_key: str | None,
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
        cluster_uuid = self._resolve_cluster_uuid(to)
        if cluster_uuid is None:
            raise LookupError(f"Unknown target agent: {to}")

        def accept_local() -> int:
            _, place, _ = self.writes.read_route_snapshot(cluster_uuid)
            accepted = self.writes.accept(
                InboundRequest(
                    cluster_uuid,
                    place.generation,
                    OriginPrincipal(principal),
                    OperationKey(op_key),
                    "chat",
                    content,
                )
            )
            return accepted.receipt.inbox_id

        inbox_id = await asyncio.to_thread(accept_local)
        return {
            "delivered": True,
            "kind": "cluster",
            "agent_alias": self._cluster_alias_for(cluster_uuid),
            "agent_uuid": str(cluster_uuid),
            "inbox_id": inbox_id,
        }

    async def spawn_agent(self, params: Mapping[str, object]) -> dict[str, object]:
        births = self.birth_service
        if births is None:
            raise RuntimeError("Agent spawning is not configured on this host")
        request = SpawnAgent.model_validate(dict(params))
        alias, agent_uuid = await births.create_external_child(None, request)
        harness = self.provider_roster.get(agent_uuid)
        return {
            "alias": alias,
            "uuid": str(agent_uuid),
            "harness": None if harness is None else harness.value,
            "model": request.model,
            "machine": self.local_node,
        }

    async def interrupt_agent(self, target: int | str) -> dict[str, object]:
        cluster_uuid = self._resolve_cluster_uuid(target)
        if cluster_uuid is None:
            raise LookupError(f"Unknown cluster agent: {target}")
        running = await asyncio.to_thread(self._read_cluster_running_inbox, cluster_uuid)
        if running is None:
            return {"agent_uuid": str(cluster_uuid), "interrupted": False}
        inbox_id, generation = running
        _ = await asyncio.to_thread(
            lambda: self.turns.request_cancel(cluster_uuid, inbox_id, generation=generation)
        )
        return {"agent_uuid": str(cluster_uuid), "interrupted": True, "inbox_id": inbox_id}

    async def create_subscription(
        self,
        agent_alias: int,
        event_types: tuple[str, ...],
        delivery_mode: str,
        webhook_url: str | None,
        hmac_secret: str | None,
    ) -> dict[str, object]:
        def run() -> dict[str, object]:
            ext = self._resolve_external(agent_alias)
            if ext is None:
                raise LookupError(f"Unknown external agent alias: {agent_alias}")
            sub_id = str(self.allocate_uuid())
            with self._open() as conn:
                sub = self.store.create_subscription(
                    conn,
                    subscription_id=sub_id,
                    agent_uuid=ext.uuid,
                    event_types=event_types,
                    delivery_mode=delivery_mode,
                    webhook_url=webhook_url,
                    hmac_secret=hmac_secret,
                    now=self._now_iso(),
                )
            return {
                "id": sub.id,
                "agent_alias": ext.alias,
                "agent_uuid": sub.agent_uuid,
                "event_types": list(sub.event_types),
                "delivery_mode": sub.delivery_mode,
                "webhook_url": sub.webhook_url,
                "created_at": sub.created_at,
            }

        return await asyncio.to_thread(run)

    async def list_subscriptions(self, agent_alias: int | None) -> list[dict[str, object]]:
        def run() -> list[dict[str, object]]:
            target_uuid: str | None = None
            if agent_alias is not None:
                ext = self._resolve_external(agent_alias)
                if ext is None:
                    raise LookupError(f"Unknown external agent alias: {agent_alias}")
                target_uuid = ext.uuid
            with self._open(read_only=True) as conn:
                subs = self.store.list_subscriptions(conn, agent_uuid=target_uuid)
            return [
                {
                    "id": s.id,
                    "agent_uuid": s.agent_uuid,
                    "event_types": list(s.event_types),
                    "delivery_mode": s.delivery_mode,
                    "webhook_url": s.webhook_url,
                    "created_at": s.created_at,
                }
                for s in subs
            ]

        return await asyncio.to_thread(run)

    async def delete_subscription(self, subscription_id: str) -> bool:
        def run() -> bool:
            with self._open() as conn:
                return self.store.delete_subscription(conn, subscription_id, now=self._now_iso())

        return await asyncio.to_thread(run)

    async def poll_events(
        self, agent_alias: int | None, *, after_id: int, limit: int
    ) -> list[dict[str, object]]:
        agent_uuid: str | None = None
        if agent_alias is not None:
            ext = await asyncio.to_thread(self._resolve_external, agent_alias)
            if ext is None:
                raise LookupError(f"Unknown external agent alias: {agent_alias}")
            agent_uuid = ext.uuid
        events = self.hub.poll_since(agent_uuid, after_id=after_id, limit=limit)
        return [event.to_wire() for event in events]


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
) -> tuple[HostExternalMcpBridge, APIRouter]:
    host_db_path = ensure_host_db(state_dir, darwin=darwin, applied_at=_format_utc(clock()))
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
    router = create_external_mcp_router(auth, mcp_service, hub)
    return bridge, router
