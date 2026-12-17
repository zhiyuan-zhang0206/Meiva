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

from base.agents.inbox.host_write import NotCurrentHostError
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.daemon.schedules.host_definition import HostScheduleDefinition, read_host_schedules
from base.daemon.schedules.host_read import ScheduleReadRow, read_local_schedule_rows
from base.daemon.schedules.host_read_store import ScheduleReadUnavailableError
from base.db.sqlite.write import read_transaction
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.external_mcp import EventHub, SubscriptionTarget

from ..birth import ManagedBirthService
from ..config import AgentConfig, ManagedBirthFacts
from ..host_db import (
    AgentSummaryInput,
    AmbiguousAgentAliasError,
    AppliedExternalInbox,
    ClusterAgentSummary,
    ExternalAgentRecord,
    ExternalAgentStore,
    ExternalScheduleRecord,
    ExternalScheduleStore,
    HostSyncClient,
    PeerSyncTarget,
    append_sync_event,
    ensure_external_agent_outbox_seeded,
    host_sync_peer_route,
    read_cluster_agent_summaries,
    sync_local_agent_summaries,
)
from ..peer.endpoint import resolve_peer_endpoint
from ..peer.listener import PeerRoute
from ..peer.peer_worker import PeerWorker
from .external_http import ExternalWatch, format_utc
from .mcp_ops.external_mcp_ops import run_schedule_loop_once
from .quote_admission import format_external_inbox_content

_log = logging.getLogger(__name__)


def external_sender_context(
    ext: ExternalAgentRecord | None, from_alias: int | None
) -> tuple[str, str | None]:
    if ext is not None:
        meta = {"external_sender": {"alias": ext.alias, "label": ext.label, "uuid": ext.uuid}}
        return f"external:{ext.uuid}", json.dumps(meta, separators=(",", ":"))
    if from_alias is not None:
        return f"external:{from_alias}", json.dumps(
            {"external_sender": {"alias": from_alias}}, separators=(",", ":")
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
        for row in local_rows_fn():
            if row.get("id") == schedule_id:
                kind = "machine" if row.get("source") == "machine" else "local agent"
                raise PermissionError(f"Schedule {schedule_id} is a read-only {kind} schedule")
        raise LookupError(f"Unknown schedule_id: {schedule_id}")
    updated = schedule_store.manage_schedule(conn, schedule_id, action, now=now)
    return updated, action == "run_now"


def _collect_cluster_alias_candidates(
    target: int,
    summaries: Sequence[ClusterAgentSummary],
    *,
    aliases: LegacyAgentAliases | None,
    birth_service: ManagedBirthService | None,
    managed_births: Mapping[UUID, ManagedBirthFacts],
    local_node: str,
) -> dict[str, tuple[str | None, str]]:
    cluster: dict[str, tuple[str | None, str]] = {}
    if aliases is not None and (found := aliases.by_alias.get(target)) is not None:
        cluster[str(found)] = (None, local_node)
    if birth_service is not None and (found := birth_service.lookup(target)) is not None:
        _ = cluster.setdefault(str(found), (None, local_node))
    for uid, birth in managed_births.items():
        if birth.alias == target:
            cluster[str(uid)] = (birth.label, local_node)
    for summary in summaries:
        if summary.agent_id == target:
            with suppress(ValueError):
                _ = UUID(summary.agent_uuid)
                cluster[summary.agent_uuid] = (summary.name, summary.host)
    return cluster


def _resolve_target_int(
    target: int,
    *,
    store: ExternalAgentStore,
    aliases: LegacyAgentAliases | None,
    birth_service: ManagedBirthService | None,
    managed_births: Mapping[UUID, ManagedBirthFacts],
    local_node: str,
    open_db: Callable[[], AbstractContextManager[Connection]],
) -> ExternalAgentRecord | UUID | None:
    with open_db() as conn:
        ext_matches = store.list_by_alias(conn, target)
        summaries = read_cluster_agent_summaries(conn)
    cluster = _collect_cluster_alias_candidates(
        target,
        summaries,
        aliases=aliases,
        birth_service=birth_service,
        managed_births=managed_births,
        local_node=local_node,
    )
    if not ext_matches and not cluster:
        return None
    if len(ext_matches) + len(cluster) == 1:
        return ext_matches[0] if ext_matches else UUID(next(iter(cluster)))
    if not cluster:
        raise AmbiguousAgentAliasError(target, ext_matches)
    choices = [
        *(f"(uuid={e.uuid}, label={e.label!r}, host={e.connected_host!r})" for e in ext_matches),
        *(f"(uuid={u}, label={lbl!r}, host={h!r})" for u, (lbl, h) in sorted(cluster.items())),
    ]
    raise ValueError(
        f"Alias {target} is ambiguous across multiple agents: {', '.join(choices)}; address by UUID."
    )


def resolve_agent_target(
    target: int | str,
    *,
    store: ExternalAgentStore,
    provider_roster: Mapping[UUID, Harness],
    aliases: LegacyAgentAliases | None,
    birth_service: ManagedBirthService | None,
    managed_births: Mapping[UUID, ManagedBirthFacts],
    local_node: str,
    writes: HostLocalWrites,
    open_db: Callable[[], AbstractContextManager[Connection]],
) -> ExternalAgentRecord | UUID | None:
    if not isinstance(target, str):
        return _resolve_target_int(
            target,
            store=store,
            aliases=aliases,
            birth_service=birth_service,
            managed_births=managed_births,
            local_node=local_node,
            open_db=open_db,
        )
    with open_db() as conn:
        if (ext := store.get_by_uuid(conn, target)) is not None:
            return ext
        summaries = read_cluster_agent_summaries(conn)
    try:
        parsed = UUID(target)
    except ValueError:
        return None
    if parsed in provider_roster or (aliases is not None and parsed in aliases.by_agent):
        return parsed
    if any(s.agent_uuid == str(parsed) for s in summaries):
        return parsed
    try:
        _ = writes.read_route_evidence(parsed)
        return parsed
    except NotCurrentHostError:
        return None


def read_cluster_running_inbox(writes: HostLocalWrites, agent: UUID) -> tuple[int, int] | None:
    with writes.local_turn_transaction(agent, write=False) as (conn, state):
        if not state.writable:
            return None
        try:
            row = object_of(
                conn.execute(
                    "SELECT inbox_id FROM host_turns WHERE status = 'running' ORDER BY inbox_id DESC LIMIT 1"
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


def cluster_host_node(
    writes: HostLocalWrites,
    open_db: Callable[[], AbstractContextManager[Connection]],
    cluster_uuid: UUID,
) -> str | None:
    try:
        _, place, _ = writes.read_route_snapshot(cluster_uuid)
        return place.host_node
    except NotCurrentHostError:
        with open_db() as conn:
            for summary in read_cluster_agent_summaries(conn):
                if summary.agent_uuid == str(cluster_uuid):
                    return summary.host
        return None


def _opt_utc(value: datetime | None) -> str | None:
    return None if value is None else format_utc(value)


def _local_schedule_parties(
    defn: HostScheduleDefinition,
    read_row: ScheduleReadRow | None,
    *,
    agent_uuid: UUID | None,
    alias: int | None,
    cluster_alias_for: Callable[[UUID], int | None],
) -> tuple[str | None, int | None, str | None, int | None]:
    creator_uuid = None if agent_uuid is None else str(agent_uuid)
    creator_alias = (
        alias
        if agent_uuid is not None
        else (None if read_row is None else read_row.created_by_agent_id)
    )
    if defn.wake is not None:
        return str(defn.wake.agent), cluster_alias_for(defn.wake.agent), creator_uuid, creator_alias
    return creator_uuid, alias, creator_uuid, creator_alias


def _format_local_schedule_row(
    defn: HostScheduleDefinition,
    read_row: ScheduleReadRow | None,
    *,
    agent_uuid: UUID | None,
    alias: int | None,
    cluster_alias_for: Callable[[UUID], int | None],
    local_node: str,
    source: str = "local_agent",
) -> dict[str, object]:
    default_status = "scheduled" if defn.enabled else "stopped"
    default_prefix = "machine-schedule" if source == "machine" else "local-schedule"
    target_uuid, target_alias, creator_uuid, creator_alias = _local_schedule_parties(
        defn, read_row, agent_uuid=agent_uuid, alias=alias, cluster_alias_for=cluster_alias_for
    )
    return {
        "id": defn.schedule_id,
        "name": read_row.name if read_row is not None else f"{default_prefix}-{defn.schedule_id}",
        "description": None if read_row is None else read_row.description,
        "trigger_kind": defn.trigger_kind,
        "target_agent_uuid": target_uuid,
        "target_alias": target_alias,
        "creator_agent_uuid": creator_uuid,
        "creator_alias": creator_alias,
        "message": None if defn.wake is None else defn.wake.content,
        "run_at": _opt_utc(defn.run_at),
        "cron_expr": defn.cron_expr,
        "interval_seconds": defn.interval_seconds,
        "timezone": defn.timezone,
        "timeout_seconds": defn.timeout_seconds,
        "next_launch_at": _opt_utc(defn.next_launch_at),
        "enabled": defn.enabled,
        "status": read_row.status if read_row is not None else default_status,
        "last_error": (
            None if read_row is None or read_row.last_error is None else read_row.last_error.value
        ),
        "machine": local_node,
        "created_at": None if read_row is None else format_utc(read_row.created_at),
        "updated_at": None if read_row is None else format_utc(read_row.updated_at),
        "source": source,
        "read_only": True,
    }


def _read_schedules_from_conn(
    conn: Connection,
    *,
    agent_uuid: UUID | None,
    alias: int | None,
    generation: int,
    cluster_alias_for: Callable[[UUID], int | None],
    local_node: str,
    source: str,
) -> list[dict[str, object]]:
    definitions = read_host_schedules(conn)
    if not definitions:
        return []
    try:
        facts = read_local_schedule_rows(
            conn,
            machine=local_node,
            host_agent_id=alias,
            generation=generation,
            paused=False,
        )
        by_id = {row.id: row for row in facts.rows}
    except (ScheduleReadUnavailableError, OperationalError, ValueError):
        by_id = {}
    return [
        _format_local_schedule_row(
            defn,
            by_id.get(defn.schedule_id),
            agent_uuid=agent_uuid,
            alias=alias,
            cluster_alias_for=cluster_alias_for,
            local_node=local_node,
            source=source,
        )
        for defn in definitions
    ]


def read_local_agent_schedules(
    writes: HostLocalWrites,
    provider_roster: Mapping[UUID, object],
    cluster_alias_for: Callable[[UUID], int | None],
    local_node: str,
) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for agent_uuid in sorted(provider_roster, key=str):
        alias = cluster_alias_for(agent_uuid)
        with (
            suppress(NotCurrentHostError, OperationalError, OSError),
            writes.local_turn_transaction(agent_uuid, write=False) as (conn, state),
        ):
            out.extend(
                _read_schedules_from_conn(
                    conn,
                    agent_uuid=agent_uuid,
                    alias=alias,
                    generation=state.placement.generation,
                    cluster_alias_for=cluster_alias_for,
                    local_node=local_node,
                    source="local_agent",
                )
            )
    return out


def read_local_machine_schedules(
    writes: HostLocalWrites,
    cluster_alias_for: Callable[[UUID], int | None],
    local_node: str,
) -> list[dict[str, object]]:
    database = writes.node.node_database
    if not database.is_file():
        return []
    with (
        suppress(OperationalError, OSError, ValueError),
        read_transaction(database, timeout_s=writes.node.timeout_s) as conn,
    ):
        return _read_schedules_from_conn(
            conn,
            agent_uuid=None,
            alias=None,
            generation=0,
            cluster_alias_for=cluster_alias_for,
            local_node=local_node,
            source="machine",
        )
    return []


class HostScheduleSubscriptionMixin:
    __slots__ = ()
    local_node: str
    clock: Callable[[], datetime]
    allocate_uuid: Callable[[], UUID]
    hub: EventHub
    writes: HostLocalWrites
    provider_roster: Mapping[UUID, Harness]
    store: ExternalAgentStore
    schedule_store: ExternalScheduleStore

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]: ...
    def now_iso(self) -> str: ...
    def resolve_target(self, target: int | str) -> ExternalAgentRecord | UUID | None: ...
    def _get_ext(self, conn: Connection, agent_uuid: str) -> ExternalAgentRecord: ...
    def _cluster_alias_for(self, agent: UUID) -> int | None: ...

    async def send_message(
        self,
        to: int | str,
        content: str,
        *,
        from_agent_uuid: str | None = None,
        operation_key: str | None = None,
    ) -> dict[str, object]: ...

    def _resolve_agent_pair(self, target: int | str) -> tuple[str, int | None]:
        resolved = self.resolve_target(target)
        if isinstance(resolved, ExternalAgentRecord):
            return resolved.uuid, resolved.alias
        if isinstance(resolved, UUID):
            return str(resolved), self._cluster_alias_for(resolved)
        raise LookupError(f"Unknown target agent: {target}")

    def _read_local_schedules(self) -> list[dict[str, object]]:
        return [
            *read_local_agent_schedules(
                self.writes, self.provider_roster, self._cluster_alias_for, self.local_node
            ),
            *read_local_machine_schedules(self.writes, self._cluster_alias_for, self.local_node),
        ]

    async def list_schedules(self) -> list[dict[str, object]]:
        def run() -> list[dict[str, object]]:
            with self.open_db(read_only=True) as conn:
                ext_rows = [rec.to_wire() for rec in self.schedule_store.list_schedules(conn)]
            return [*ext_rows, *self._read_local_schedules()]

        return await asyncio.to_thread(run)

    async def get_schedule(self, schedule_id: int) -> dict[str, object]:
        def run() -> dict[str, object]:
            with self.open_db(read_only=True) as conn:
                rec = self.schedule_store.get_schedule(conn, schedule_id)
                if rec is not None:
                    return rec.to_wire()
            for row in self._read_local_schedules():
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
    ) -> dict[str, object]:
        if script is not None:
            raise ValueError(
                "Unsigned script schedules are not supported in PG-free mode; provide message instead"
            )

        def run() -> dict[str, object]:
            if target_agent is None:
                raise ValueError("target_agent is required")
            target_uuid, target_alias = self._resolve_agent_pair(target_agent)
            chosen_machine = machine.strip() if machine and machine.strip() else self.local_node
            with self.open_db() as conn:
                rec = self.schedule_store.create_schedule(
                    conn,
                    name=name,
                    description=description,
                    trigger_kind=trigger_kind,
                    target_agent_uuid=target_uuid,
                    target_alias=target_alias,
                    creator_agent_uuid=None,
                    creator_alias=None,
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
            with self.open_db() as conn:
                return sync_manage_external_schedule(
                    conn,
                    self.schedule_store,
                    schedule_id,
                    action,
                    self.clock(),
                    self._read_local_schedules,
                )

        rec, run_now = await asyncio.to_thread(run_update)
        if not run_now:
            return {**rec.to_wire(), "action": action}
        try:
            delivery = await self.send_message(
                rec.target_agent_uuid,
                rec.message,
                from_agent_uuid=rec.creator_agent_uuid,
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
        agent_uuid: str,
        event_types: tuple[str, ...],
        delivery_mode: str,
        webhook_url: str | None,
        hmac_secret: str | None,
        *,
        subscription_id: str | None = None,
        expires_at: str | None = None,
        prev_secret_until: str | None = None,
    ) -> dict[str, object]:
        def run() -> dict[str, object]:
            with self.open_db() as conn:
                ext = self._get_ext(conn, agent_uuid)
                sub = self.store.create_subscription(
                    conn,
                    subscription_id=subscription_id or str(self.allocate_uuid()),
                    agent_uuid=ext.uuid,
                    event_types=event_types,
                    delivery_mode=delivery_mode,
                    webhook_url=webhook_url,
                    hmac_secret=hmac_secret,
                    now=self.now_iso(),
                    expires_at=expires_at,
                    prev_secret_until=prev_secret_until,
                )
            return {
                "id": sub.id,
                "agent_uuid": sub.agent_uuid,
                "agent_alias": ext.alias,
                "expires_at": sub.expires_at,
                "created_at": sub.created_at,
            }

        return await asyncio.to_thread(run)

    async def delete_subscription(self, subscription_id: str) -> bool:
        def run() -> bool:
            with self.open_db() as conn:
                return self.store.delete_subscription(conn, subscription_id, now=self.now_iso())

        return await asyncio.to_thread(run)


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
    hub: EventHub
    loop: asyncio.AbstractEventLoop | None
    external_watch: ExternalWatch
    provider_roster: Mapping[UUID, Harness]
    managed_births: Mapping[UUID, ManagedBirthFacts]
    configured_agents: Sequence[AgentConfig]

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]: ...
    def now_iso(self) -> str: ...
    def _cluster_alias_for(self, agent: UUID) -> int | None: ...
    def _read_cluster_running_inbox(self, agent: UUID) -> tuple[int, int] | None: ...

    def list_targets_for(self, agent_uuid: str) -> tuple[SubscriptionTarget, ...]:
        with self.open_db(read_only=True) as conn:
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
                expires_at=s.expires_at,
                prev_hmac_secret=s.prev_hmac_secret,
                prev_secret_until=s.prev_secret_until,
            )
            for s in subs
        )

    def _publish_event(self, event_type: str, agent_uuid: str, payload: dict[str, object]) -> None:
        targets = self.list_targets_for(agent_uuid)
        loop = self.loop
        if loop is None:
            with suppress(RuntimeError):
                loop = asyncio.get_running_loop()
        if loop is not None and loop.is_running():
            _ = loop.call_soon_threadsafe(
                self.hub.queue_webhook_publish, event_type, agent_uuid, payload, targets
            )
        else:
            _ = self.hub.record_event(event_type, agent_uuid, payload)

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

    async def on_synced_external_inbox(self, items: Sequence[AppliedExternalInbox]) -> None:
        if not items:
            return
        agent_uuids = tuple(dict.fromkeys(item.agent_uuid for item in items))

        def _load_agents() -> dict[str, ExternalAgentRecord]:
            found: dict[str, ExternalAgentRecord] = {}
            with self.open_db(read_only=True) as conn:
                for uid in agent_uuids:
                    if (rec := self.store.get_by_uuid(conn, uid)) is not None:
                        found[uid] = rec
            return found

        ext_by_uuid = await asyncio.to_thread(_load_agents)
        for item in items:
            ext = ext_by_uuid.get(item.agent_uuid)
            payload: dict[str, object] = {
                "inbox_id": item.inbox_id,
                "agent_alias": None if ext is None else ext.alias,
                "from_principal": item.from_principal,
                "from_alias": item.from_alias,
                "content": format_external_inbox_content(item.content, item.quote_json),
                "operation_key": item.operation_key,
                "created_at": item.created_at,
            }
            if ext is None or ext.connected_host == self.local_node:
                self._publish_event("inbox_message", item.agent_uuid, payload)
            else:
                _ = self.hub.record_event("inbox_message", item.agent_uuid, payload)
            with suppress(ValueError):
                self.external_watch.publish(UUID(item.agent_uuid))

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
            on_external_inbox=self.on_synced_external_inbox,
        )
        await client.run(stop)
