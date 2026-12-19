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

from base.agents.inbox.host_write import (
    NotCurrentHostError,
)
from base.agents.incarnation.identity import try_parse_agent_alias
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.external_mcp import EventHub, SubscriptionTarget

from ..birth import ManagedBirthService
from ..capabilities.decisions import ScheduleSpec, trigger_kind_of
from ..capabilities.service import HostCapabilityService
from ..config import AgentConfig, ManagedBirthFacts
from ..host_db import (
    AgentSummaryInput,
    AmbiguousAgentAliasError,
    ClusterAgentSummary,
    HostSyncClient,
    PeerSyncTarget,
    host_sync_peer_route,
    mcp_subscriptions,
    read_cluster_agent_summaries,
    sync_local_agent_summaries,
)
from ..peer.agent_label import ShownLabels
from ..peer.endpoint import resolve_peer_endpoint
from ..peer.listener import PeerRoute
from ..peer.peer_worker import PeerWorker

_log = logging.getLogger(__name__)


def _collect_cluster_alias_candidates(
    target: int,
    summaries: Sequence[ClusterAgentSummary],
    *,
    aliases: LegacyAgentAliases | None,
    birth_service: ManagedBirthService | None,
    managed_births: Mapping[UUID, ManagedBirthFacts],
) -> set[str]:
    cluster: set[str] = set()
    if aliases is not None and (found := aliases.by_alias.get(target)) is not None:
        cluster.add(str(found))
    if birth_service is not None and (found := birth_service.lookup(target)) is not None:
        cluster.add(str(found))
    cluster.update(str(uid) for uid, birth in managed_births.items() if birth.alias == target)
    for summary in summaries:
        if summary.agent_id == target:
            with suppress(ValueError):
                cluster.add(str(UUID(summary.agent_uuid)))
    return cluster


def _resolve_target_int(
    target: int,
    *,
    aliases: LegacyAgentAliases | None,
    birth_service: ManagedBirthService | None,
    managed_births: Mapping[UUID, ManagedBirthFacts],
    open_db: Callable[[], AbstractContextManager[Connection]],
) -> UUID | None:
    with open_db() as conn:
        summaries = read_cluster_agent_summaries(conn)
    cluster = _collect_cluster_alias_candidates(
        target,
        summaries,
        aliases=aliases,
        birth_service=birth_service,
        managed_births=managed_births,
    )
    if not cluster:
        return None
    if len(cluster) == 1:
        return UUID(next(iter(cluster)))
    raise AmbiguousAgentAliasError(target, sorted(cluster))


def resolve_agent_target(
    target: int | str,
    *,
    provider_roster: Mapping[UUID, Harness],
    aliases: LegacyAgentAliases | None,
    birth_service: ManagedBirthService | None,
    managed_births: Mapping[UUID, ManagedBirthFacts],
    writes: HostLocalWrites,
    open_db: Callable[[], AbstractContextManager[Connection]],
) -> UUID | None:
    parsed = None
    if isinstance(target, str):
        with suppress(ValueError):
            parsed = UUID(target)
    if parsed is None:
        alias = try_parse_agent_alias(target)
        if alias is None or alias > 2**63 - 1:
            return None
        return _resolve_target_int(
            alias,
            aliases=aliases,
            birth_service=birth_service,
            managed_births=managed_births,
            open_db=open_db,
        )
    with open_db() as conn:
        summaries = read_cluster_agent_summaries(conn)
    if parsed in provider_roster or (aliases is not None and parsed in aliases.by_agent):
        return parsed
    if any(s.agent_uuid == str(parsed) for s in summaries):
        return parsed
    try:
        _ = writes.read_route_evidence(parsed)
        return parsed
    except NotCurrentHostError:
        return None


def read_cluster_running_inbox(writes: HostLocalWrites, agent: UUID) -> int | None:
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
            return row[0]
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


class HostScheduleSubscriptionMixin:
    __slots__ = ()
    local_node: str
    clock: Callable[[], datetime]
    allocate_uuid: Callable[[], UUID]
    hub: EventHub
    writes: HostLocalWrites
    provider_roster: Mapping[UUID, Harness]
    capabilities: HostCapabilityService

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]: ...
    def now_iso(self) -> str: ...
    def resolve_target(self, target: int | str) -> UUID | None: ...
    def _cluster_alias_for(self, agent: UUID) -> int | None: ...

    async def list_schedules(self) -> list[dict[str, object]]:
        return await self.capabilities.list_schedules(None)

    async def get_schedule(self, schedule_id: int) -> dict[str, object]:
        return await self.capabilities.get_schedule(schedule_id, None)

    async def create_schedule(
        self,
        *,
        name: str,
        trigger_kind: str,
        message: str,
        target_agent: int | str | None = None,
        run_at: str | None = None,
        cron_expr: str | None = None,
        interval_seconds: int | None = None,
        timezone: str | None = None,
        timeout_seconds: int = 600,
        description: str | None = None,
        enabled: bool = True,
        creator: str | None = None,
    ) -> dict[str, object]:
        if target_agent is None:
            raise ValueError("target_agent is required")
        spec = ScheduleSpec(
            name=name,
            trigger_kind=trigger_kind_of(trigger_kind),
            message=message,
            target=target_agent,
            run_at=run_at,
            cron_expr=cron_expr,
            interval_seconds=interval_seconds,
            timezone=timezone,
            timeout_seconds=timeout_seconds,
            description=description,
            enabled=enabled,
        )
        return await self.capabilities.create_schedule(spec, creator=None, external=creator)

    async def manage_schedule(self, schedule_id: int, action: str) -> dict[str, object]:
        return await self.capabilities.manage_schedule(schedule_id, action, caller=None)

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
                sub = mcp_subscriptions.create_subscription(
                    conn,
                    subscription_id=subscription_id or str(self.allocate_uuid()),
                    agent_uuid=agent_uuid,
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
                "agent_alias": self._cluster_alias_for(UUID(agent_uuid)),
                "expires_at": sub.expires_at,
                "created_at": sub.created_at,
            }

        return await asyncio.to_thread(run)

    async def delete_subscription(self, subscription_id: str) -> bool:
        def run() -> bool:
            with self.open_db() as conn:
                return mcp_subscriptions.delete_subscription(conn, subscription_id)

        return await asyncio.to_thread(run)


def configured_agent_maps(
    configs: Sequence[AgentConfig],
) -> tuple[dict[UUID, bool], dict[UUID, str | None]]:
    display: dict[UUID, bool] = {}
    models: dict[UUID, str | None] = {}
    for entry in configs:
        display[entry.agent] = (
            True if entry.directory_facts is None else entry.directory_facts.display_to_user
        )
        models[entry.agent] = entry.model
    return display, models


class HostSyncMixin:
    __slots__ = ()
    host_db_path: Path
    local_node: str
    writes: HostLocalWrites
    clock: Callable[[], datetime]
    hub: EventHub
    loop: asyncio.AbstractEventLoop | None
    provider_roster: Mapping[UUID, Harness]
    managed_births: Mapping[UUID, ManagedBirthFacts]
    configured_agents: Sequence[AgentConfig]
    labels: ShownLabels

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]: ...
    def now_iso(self) -> str: ...
    def _cluster_alias_for(self, agent: UUID) -> int | None: ...
    def _read_cluster_running_inbox(self, agent: UUID) -> int | None: ...

    def list_targets_for(self, agent_uuid: str) -> tuple[SubscriptionTarget, ...]:
        with self.open_db(read_only=True) as conn:
            subs = (
                *mcp_subscriptions.list_subscriptions(conn, agent_uuid=agent_uuid),
                *mcp_subscriptions.list_subscriptions(conn, agent_uuid="*"),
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

    def sync_route(self) -> PeerRoute:
        return host_sync_peer_route(self.host_db_path, local_host=self.local_node)

    def seed_sync_state(self, agents: Sequence[UUID] | None = None) -> None:
        """Publish the local Agents' summaries (all of them, or just `agents`) to the cluster."""
        cfg_display, cfg_models = configured_agent_maps(self.configured_agents)
        now = self.now_iso()
        chosen = tuple(self.provider_roster if agents is None else agents)
        shown = self.labels.read(chosen)
        items: list[AgentSummaryInput] = []
        for agent_uuid in chosen:
            alias = self._cluster_alias_for(agent_uuid)
            harness = self.provider_roster.get(agent_uuid)
            if alias is None or harness is None:
                continue
            birth = self.managed_births.get(agent_uuid)
            disp = cfg_display.get(agent_uuid, True) if birth is None else birth.display_to_user
            status = (
                None
                if self.writes.client_owned(agent_uuid)
                else (
                    "running"
                    if self._read_cluster_running_inbox(agent_uuid) is not None
                    else "idle"
                )
            )
            items.append(
                AgentSummaryInput(
                    agent_id=alias,
                    agent_uuid=str(agent_uuid),
                    host=self.local_node,
                    updated_at=now,
                    name=shown[agent_uuid],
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
