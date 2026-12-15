from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, suppress
from datetime import datetime
from functools import partial
from pathlib import Path
from sqlite3 import Connection, OperationalError
from uuid import UUID

import httpx

from base.agents.inbox.owner_write import NotCurrentOwnerError
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.daemon.schedules.owner_definition import OwnerScheduleDefinition, read_owner_schedules
from base.daemon.schedules.owner_read import ScheduleReadRow, read_local_schedule_rows
from base.daemon.schedules.owner_read_store import ScheduleReadUnavailableError
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.external_mcp import EventHub, OAuthClientInfo

from ..birth import ManagedBirthService
from ..config import AgentConfig, ManagedBirthFacts
from ..host_db import (
    AgentSummaryInput,
    ExternalAgentRecord,
    ExternalAgentStore,
    ExternalScheduleRecord,
    ExternalScheduleStore,
    HostSyncClient,
    PeerSyncTarget,
    WorkStepInput,
    append_sync_event,
    ensure_external_agent_outbox_seeded,
    host_sync_peer_route,
    read_cluster_agent_summaries,
    sync_local_agent_summaries,
)
from ..peer.endpoint import resolve_peer_endpoint
from ..peer.listener import PeerRoute
from ..peer.peer_worker import PeerWorker
from .external_http import format_utc
from .external_mcp_ops import run_schedule_loop_once

_log = logging.getLogger(__name__)


class HostOAuthMixin:
    __slots__ = ()
    store: ExternalAgentStore

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]: ...

    def register_client(
        self, client_id: str, client_name: str, redirect_uris: tuple[str, ...], now: str
    ) -> OAuthClientInfo:
        with self.open_db() as conn:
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
        with self.open_db(read_only=True) as conn:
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
        with self.open_db() as conn:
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
        with self.open_db() as conn:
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
        with self.open_db() as conn:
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
        with self.open_db(read_only=True) as conn:
            return self.store.verify_token(
                conn, token_hash=token_hash, token_kind=token_kind, now_ts=now_ts
            )

    def revoke_token(self, *, token_hash: str) -> None:
        with self.open_db() as conn:
            self.store.revoke_token(conn, token_hash=token_hash)


def parse_work_step_inputs(steps: Sequence[Mapping[str, object]]) -> list[WorkStepInput]:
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


def external_sender_context(
    ext: ExternalAgentRecord | None, from_alias: int | None
) -> tuple[str, str | None]:
    if ext is not None:
        return (
            f"external:{ext.uuid}",
            json.dumps(
                {"external_sender": {"alias": ext.alias, "label": ext.label, "uuid": ext.uuid}},
                separators=(",", ":"),
            ),
        )
    if from_alias is not None:
        return (
            f"external:{from_alias}",
            json.dumps({"external_sender": {"alias": from_alias}}, separators=(",", ":")),
        )
    return "external:mcp", None


def sync_update_external_label(
    conn: Connection, store: ExternalAgentStore, agent_uuid: str, label: str, now: str
) -> ExternalAgentRecord:
    if label != "":
        return store.update_label(conn, agent_uuid=agent_uuid, label=label, now=now)
    _ = conn.execute(
        "UPDATE external_agents SET label = '', last_seen_at = ? WHERE uuid = ?",
        (now, agent_uuid),
    )
    updated = store.get_by_uuid(conn, agent_uuid)
    if updated is None:
        raise RuntimeError("External agent disappeared after label clear")
    _ = append_sync_event(
        conn,
        kind="external_agent",
        entity_key=updated.uuid,
        payload={
            "alias": updated.alias,
            "uuid": updated.uuid,
            "client_name": updated.client_name,
            "label": updated.label,
            "harness": updated.harness,
            "connected_host": updated.connected_host,
            "status": updated.status,
            "last_seen_at": updated.last_seen_at,
            "created_at": updated.created_at,
            "metadata_json": json.dumps(updated.metadata, separators=(",", ":")),
        },
        updated_at=now,
        compact_entity=True,
    )
    return updated


def sync_manage_external_schedule(
    conn: Connection,
    schedule_store: ExternalScheduleStore,
    schedule_id: int,
    action: str,
    now: datetime,
    local_rows_fn: Callable[[], list[dict[str, object]]],
) -> tuple[ExternalScheduleRecord, bool]:
    rec = schedule_store.get_schedule(conn, schedule_id)
    if rec is None:
        if any(row.get("id") == schedule_id for row in local_rows_fn()):
            raise PermissionError(f"Schedule {schedule_id} is a read-only local owner schedule")
        raise LookupError(f"Unknown schedule_id: {schedule_id}")
    updated = schedule_store.manage_schedule(conn, schedule_id, action, now=now)
    return updated, action == "run_now"


def format_subscription_wire(
    sub_id: str,
    agent_uuid: str,
    event_types: tuple[str, ...],
    delivery_mode: str,
    webhook_url: str | None,
    created_at: str,
    *,
    agent_alias: int | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": sub_id,
        "agent_uuid": agent_uuid,
        "event_types": list(event_types),
        "delivery_mode": delivery_mode,
        "webhook_url": webhook_url,
        "created_at": created_at,
    }
    if agent_alias is not None:
        payload["agent_alias"] = agent_alias
    return payload


def _resolve_cluster_uuid_str(
    target: str,
    *,
    provider_roster: Mapping[UUID, Harness],
    aliases: LegacyAgentAliases | None,
    writes: OwnerLocalWrites,
    open_db: Callable[[], AbstractContextManager[Connection]],
) -> UUID | None:
    try:
        parsed = UUID(target)
    except ValueError:
        return None
    if parsed in provider_roster or (aliases is not None and parsed in aliases.by_agent):
        return parsed
    with open_db() as conn:
        if any(s.agent_uuid == str(parsed) for s in read_cluster_agent_summaries(conn)):
            return parsed
    try:
        _ = writes.read_route_evidence(parsed)
        return parsed
    except NotCurrentOwnerError:
        return None


def _resolve_cluster_uuid_int(
    target: int,
    *,
    aliases: LegacyAgentAliases | None,
    birth_service: ManagedBirthService | None,
    open_db: Callable[[], AbstractContextManager[Connection]],
) -> UUID | None:
    if aliases is not None and (found := aliases.by_alias.get(target)) is not None:
        return found
    if birth_service is not None and (found := birth_service.lookup(target)) is not None:
        return found
    with open_db() as conn:
        for summary in read_cluster_agent_summaries(conn):
            if summary.agent_id == target:
                with suppress(ValueError):
                    return UUID(summary.agent_uuid)
    return None


def resolve_cluster_uuid(
    target: int | str,
    *,
    provider_roster: Mapping[UUID, Harness],
    aliases: LegacyAgentAliases | None,
    birth_service: ManagedBirthService | None,
    writes: OwnerLocalWrites,
    open_db: Callable[[], AbstractContextManager[Connection]],
) -> UUID | None:
    if isinstance(target, str):
        return _resolve_cluster_uuid_str(
            target,
            provider_roster=provider_roster,
            aliases=aliases,
            writes=writes,
            open_db=open_db,
        )
    return _resolve_cluster_uuid_int(
        target,
        aliases=aliases,
        birth_service=birth_service,
        open_db=open_db,
    )


def read_cluster_running_inbox(writes: OwnerLocalWrites, agent: UUID) -> tuple[int, int] | None:
    with writes.local_turn_transaction(agent, write=False) as (conn, state):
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


def cluster_owner_node(
    writes: OwnerLocalWrites,
    open_db: Callable[[], AbstractContextManager[Connection]],
    cluster_uuid: UUID,
) -> str | None:
    try:
        _, place, _ = writes.read_route_snapshot(cluster_uuid)
        return place.owner_node
    except NotCurrentOwnerError:
        with open_db() as conn:
            for summary in read_cluster_agent_summaries(conn):
                if summary.agent_uuid == str(cluster_uuid):
                    return summary.host
        return None


def _format_owner_schedule_row(
    defn: OwnerScheduleDefinition,
    read_row: ScheduleReadRow | None,
    *,
    agent_uuid: UUID,
    alias: int | None,
    cluster_alias_for: Callable[[UUID], int | None],
    local_node: str,
) -> dict[str, object]:
    default_status = "scheduled" if defn.enabled else "stopped"
    return {
        "id": defn.schedule_id,
        "name": read_row.name if read_row is not None else f"local-schedule-{defn.schedule_id}",
        "description": None if read_row is None else read_row.description,
        "trigger_kind": defn.trigger_kind,
        "target_agent_uuid": str(defn.wake.agent) if defn.wake else str(agent_uuid),
        "target_alias": cluster_alias_for(defn.wake.agent) if defn.wake else alias,
        "owner_agent_uuid": str(agent_uuid),
        "owner_alias": alias,
        "message": None if defn.wake is None else defn.wake.content,
        "run_at": None if defn.run_at is None else format_utc(defn.run_at),
        "cron_expr": defn.cron_expr,
        "interval_seconds": defn.interval_seconds,
        "timezone": defn.timezone,
        "timeout_seconds": defn.timeout_seconds,
        "next_launch_at": None if defn.next_launch_at is None else format_utc(defn.next_launch_at),
        "enabled": defn.enabled,
        "status": read_row.status if read_row is not None else default_status,
        "last_error": (
            None if read_row is None or read_row.last_error is None else read_row.last_error.value
        ),
        "machine": local_node,
        "created_at": None if read_row is None else format_utc(read_row.created_at),
        "updated_at": None if read_row is None else format_utc(read_row.updated_at),
        "source": "local_owner",
        "read_only": True,
    }


def _read_agent_owner_schedules(
    writes: OwnerLocalWrites,
    agent_uuid: UUID,
    alias: int | None,
    cluster_alias_for: Callable[[UUID], int | None],
    local_node: str,
) -> list[dict[str, object]]:
    with writes.local_turn_transaction(agent_uuid, write=False) as (conn, state):
        definitions = read_owner_schedules(conn)
        if not definitions:
            return []
        try:
            facts = read_local_schedule_rows(
                conn,
                machine=local_node,
                owner_agent_id=alias,
                generation=state.placement.generation,
                paused=False,
            )
            by_id = {row.id: row for row in facts.rows}
        except (ScheduleReadUnavailableError, OperationalError, ValueError):
            by_id = {}
    return [
        _format_owner_schedule_row(
            defn,
            by_id.get(defn.schedule_id),
            agent_uuid=agent_uuid,
            alias=alias,
            cluster_alias_for=cluster_alias_for,
            local_node=local_node,
        )
        for defn in definitions
    ]


def read_local_owner_schedules(
    writes: OwnerLocalWrites,
    provider_roster: Mapping[UUID, object],
    cluster_alias_for: Callable[[UUID], int | None],
    local_node: str,
) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for agent_uuid in sorted(provider_roster, key=str):
        alias = cluster_alias_for(agent_uuid)
        with suppress(NotCurrentOwnerError, OperationalError, OSError):
            out.extend(
                _read_agent_owner_schedules(
                    writes, agent_uuid, alias, cluster_alias_for, local_node
                )
            )
    return out


class HostScheduleSubscriptionMixin:
    __slots__ = ()
    local_node: str
    clock: Callable[[], datetime]
    allocate_uuid: Callable[[], UUID]
    hub: EventHub
    writes: OwnerLocalWrites
    provider_roster: Mapping[UUID, Harness]
    store: ExternalAgentStore
    schedule_store: ExternalScheduleStore

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]: ...
    def now_iso(self) -> str: ...
    def resolve_external(self, target: int | str) -> ExternalAgentRecord | None: ...
    def _require_external(self, agent_alias: int) -> ExternalAgentRecord: ...
    def _resolve_cluster_uuid(self, target: int | str) -> UUID | None: ...
    def _cluster_alias_for(self, agent: UUID) -> int | None: ...

    async def send_message(
        self, to: int | str, content: str, *, from_alias: int | None, operation_key: str | None
    ) -> dict[str, object]: ...

    def _resolve_agent_pair(self, target: int | str) -> tuple[str, int | None]:
        ext = self.resolve_external(target)
        if ext is not None:
            return ext.uuid, ext.alias
        cuuid = self._resolve_cluster_uuid(target)
        if cuuid is not None:
            return str(cuuid), self._cluster_alias_for(cuuid)
        raise LookupError(f"Unknown target agent: {target}")

    async def list_schedules(self) -> list[dict[str, object]]:
        def run() -> list[dict[str, object]]:
            with self.open_db(read_only=True) as conn:
                ext_rows = [rec.to_wire() for rec in self.schedule_store.list_schedules(conn)]
            local_rows = read_local_owner_schedules(
                self.writes, self.provider_roster, self._cluster_alias_for, self.local_node
            )
            return [*ext_rows, *local_rows]

        return await asyncio.to_thread(run)

    async def get_schedule(self, schedule_id: int) -> dict[str, object]:
        def run() -> dict[str, object]:
            with self.open_db(read_only=True) as conn:
                rec = self.schedule_store.get_schedule(conn, schedule_id)
                if rec is not None:
                    return rec.to_wire()
            for row in read_local_owner_schedules(
                self.writes, self.provider_roster, self._cluster_alias_for, self.local_node
            ):
                if row.get("id") == schedule_id:
                    return row
            raise LookupError(f"Unknown schedule_id: {schedule_id}")

        return await asyncio.to_thread(run)

    async def create_schedule(
        self,
        *,
        name: str,
        trigger_kind: str,
        message: str | None = None,
        script: str | None = None,
        target_agent: int | str | None = None,
        run_at: str | None = None,
        cron_expr: str | None = None,
        interval_seconds: int | None = None,
        timezone: str | None = None,
        timeout_seconds: int = 600,
        description: str | None = None,
        enabled: bool = True,
        machine: str | None = None,
        owner_agent: int | str | None = None,
    ) -> dict[str, object]:
        if script is not None:
            raise ValueError(
                "Unsigned script schedules are not supported in PG-free mode; provide message instead"
            )

        def run() -> dict[str, object]:
            effective_target = target_agent if target_agent is not None else owner_agent
            if effective_target is None:
                raise ValueError("target_agent or owner_agent is required")
            target_uuid, target_alias = self._resolve_agent_pair(effective_target)
            owner_uuid, owner_alias = (
                (None, None) if owner_agent is None else self._resolve_agent_pair(owner_agent)
            )
            chosen_machine = machine.strip() if machine and machine.strip() else self.local_node
            with self.open_db() as conn:
                rec = self.schedule_store.create_schedule(
                    conn,
                    name=name,
                    description=description,
                    trigger_kind=trigger_kind,
                    target_agent_uuid=target_uuid,
                    target_alias=target_alias,
                    owner_agent_uuid=owner_uuid,
                    owner_alias=owner_alias,
                    message=message,
                    script=script,
                    run_at=run_at,
                    cron_expr=cron_expr,
                    interval_seconds=interval_seconds,
                    timezone=timezone,
                    timeout_seconds=timeout_seconds,
                    enabled=enabled,
                    machine=chosen_machine,
                    now=self.clock(),
                )
            return rec.to_wire()

        return await asyncio.to_thread(run)

    async def manage_schedule(self, schedule_id: int, action: str) -> dict[str, object]:
        def run_update() -> tuple[ExternalScheduleRecord, bool]:
            def local() -> list[dict[str, object]]:
                return read_local_owner_schedules(
                    self.writes, self.provider_roster, self._cluster_alias_for, self.local_node
                )

            with self.open_db() as conn:
                return sync_manage_external_schedule(
                    conn, self.schedule_store, schedule_id, action, self.clock(), local
                )

        rec, run_now = await asyncio.to_thread(run_update)
        if not run_now:
            return {**rec.to_wire(), "action": action}
        target: int | str = (
            rec.target_alias if rec.target_alias is not None else rec.target_agent_uuid
        )
        try:
            delivery = await self.send_message(
                target,
                rec.message,
                from_alias=rec.owner_alias,
                operation_key=f"ext-sched-now:{rec.id}:{self.now_iso()}",
            )
        except Exception as exc:
            err_msg = str(exc)

            def _mark_err() -> ExternalScheduleRecord:
                with self.open_db() as conn:
                    return self.schedule_store.record_dispatch_result(
                        conn, rec.id, last_error=err_msg, now=self.clock()
                    )

            _ = await asyncio.to_thread(_mark_err)
            raise
        return {**rec.to_wire(), "action": "run_now", "delivery": delivery}

    async def run_schedule_loop(self, stop: asyncio.Event, *, poll_s: float = 1.0) -> None:
        while not stop.is_set():
            try:
                await run_schedule_loop_once(
                    open_db=self.open_db,
                    schedule_store=self.schedule_store,
                    clock=self.clock,
                    send_message=self.send_message,
                )
            except Exception as exc:
                _log.warning("External schedule poll failed: %s", exc)
            with suppress(TimeoutError):
                _ = await asyncio.wait_for(stop.wait(), timeout=poll_s)

    async def create_subscription(
        self,
        agent_alias: int,
        event_types: tuple[str, ...],
        delivery_mode: str,
        webhook_url: str | None,
        hmac_secret: str | None,
    ) -> dict[str, object]:
        def run() -> dict[str, object]:
            ext = self._require_external(agent_alias)
            with self.open_db() as conn:
                sub = self.store.create_subscription(
                    conn,
                    subscription_id=str(self.allocate_uuid()),
                    agent_uuid=ext.uuid,
                    event_types=event_types,
                    delivery_mode=delivery_mode,
                    webhook_url=webhook_url,
                    hmac_secret=hmac_secret,
                    now=self.now_iso(),
                )
            return format_subscription_wire(
                sub.id,
                sub.agent_uuid,
                sub.event_types,
                sub.delivery_mode,
                sub.webhook_url,
                sub.created_at,
                agent_alias=ext.alias,
            )

        return await asyncio.to_thread(run)

    async def list_subscriptions(self, agent_alias: int | None) -> list[dict[str, object]]:
        def run() -> list[dict[str, object]]:
            target_uuid = None if agent_alias is None else self._require_external(agent_alias).uuid
            with self.open_db(read_only=True) as conn:
                subs = self.store.list_subscriptions(conn, agent_uuid=target_uuid)
            return [
                format_subscription_wire(
                    s.id, s.agent_uuid, s.event_types, s.delivery_mode, s.webhook_url, s.created_at
                )
                for s in subs
            ]

        return await asyncio.to_thread(run)

    async def delete_subscription(self, subscription_id: str) -> bool:
        def run() -> bool:
            with self.open_db() as conn:
                return self.store.delete_subscription(conn, subscription_id, now=self.now_iso())

        return await asyncio.to_thread(run)

    async def poll_events(
        self, agent_alias: int | None, *, after_id: int, limit: int
    ) -> list[dict[str, object]]:
        agent_uuid = (
            None
            if agent_alias is None
            else (await asyncio.to_thread(self._require_external, agent_alias)).uuid
        )
        return [
            event.to_wire()
            for event in self.hub.poll_since(agent_uuid, after_id=after_id, limit=limit)
        ]


def configured_agent_maps(
    configs: Sequence[AgentConfig],
) -> tuple[dict[UUID, str | None], dict[UUID, bool], dict[UUID, str | None]]:
    labels: dict[UUID, str | None] = {}
    display: dict[UUID, bool] = {}
    models: dict[UUID, str | None] = {}
    for entry in configs:
        label = (
            entry.directory_facts.label
            if entry.directory_facts is not None and entry.directory_facts.label
            else (None if entry.native is None else entry.native.label)
        )
        labels[entry.agent] = label
        display[entry.agent] = (
            True if entry.directory_facts is None else entry.directory_facts.display_to_user
        )
        models[entry.agent] = entry.model
    return labels, display, models


class HostSyncMixin:
    __slots__ = ()
    host_db_path: Path
    local_node: str
    clock: Callable[[], datetime]
    store: ExternalAgentStore
    provider_roster: Mapping[UUID, Harness]
    managed_births: Mapping[UUID, ManagedBirthFacts]
    configured_agents: Sequence[AgentConfig]

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]: ...
    def now_iso(self) -> str: ...
    def _cluster_alias_for(self, agent: UUID) -> int | None: ...
    def _read_cluster_running_inbox(self, agent: UUID) -> tuple[int, int] | None: ...

    def lookup_external_sender(self, agent: UUID) -> tuple[str | None, int | None]:
        with self.open_db(read_only=True) as conn:
            ext = self.store.get_by_uuid(conn, str(agent))
        return (None, None) if ext is None else (ext.label, ext.alias)

    def sync_route(self) -> PeerRoute:
        return host_sync_peer_route(self.host_db_path, local_host=self.local_node)

    def seed_sync_state(self) -> None:
        cfg_labels, cfg_display, cfg_models = configured_agent_maps(self.configured_agents)
        now = self.now_iso()
        items: list[AgentSummaryInput] = []
        for agent_uuid, harness in self.provider_roster.items():
            alias = self._cluster_alias_for(agent_uuid)
            if alias is None:
                continue
            birth = self.managed_births.get(agent_uuid)
            name = (
                birth.label if (birth is not None and birth.label) else cfg_labels.get(agent_uuid)
            )
            disp = cfg_display.get(agent_uuid, True) if birth is None else birth.display_to_user
            status = (
                "running" if self._read_cluster_running_inbox(agent_uuid) is not None else "idle"
            )
            items.append(
                AgentSummaryInput(
                    agent_id=alias,
                    agent_uuid=str(agent_uuid),
                    host=self.local_node,
                    updated_at=now,
                    name=name,
                    status=status,
                    model=cfg_models.get(agent_uuid),
                    harness=harness.value,
                    parent_agent_id=None,
                    meta_json=json.dumps({"display_to_user": disp}, separators=(",", ":")),
                )
            )
        with self.open_db() as conn:
            if items:
                _ = sync_local_agent_summaries(conn, items)
            _ = ensure_external_agent_outbox_seeded(conn, connected_host=self.local_node, now=now)

    async def run_host_sync(self, peer: PeerWorker, stop: asyncio.Event) -> None:
        if peer.http_client is None or not peer.endpoints:
            return
        targets = tuple(
            PeerSyncTarget(host=host, endpoint=httpx.URL(url))
            for host, url in peer.endpoints.items()
            if host != self.local_node
        )
        if not targets:
            return
        client = HostSyncClient(
            db_path=self.host_db_path,
            local_host=self.local_node,
            peers=targets,
            client=peer.http_client,
            clock=self.clock,
            bearer_token=peer.bearer_token,
            resolve_endpoint=partial(resolve_peer_endpoint, peer.config),
        )
        await client.run(stop)
