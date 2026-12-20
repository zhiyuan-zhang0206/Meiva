from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, suppress
from datetime import datetime
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.host.self_capability import canonical_agent_uuid
from base.api_contracts.identity import try_parse_agent_alias
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    AmbiguousAgentAliasError,
)
from meiva_meta_harness.browser_http.external_mcp import EventHub, SubscriptionTarget, WebhookEvent
from meiva_meta_harness.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError

from ...birth import ManagedBirthService
from ...config import AgentConfig, ManagedBirthFacts
from ...host_db import mcp_subscriptions


def resolve_local_agent(
    target: int | str,
    *,
    provider_roster: Mapping[UUID, Harness],
    aliases: LegacyAgentAliases | None,
    birth_service: ManagedBirthService | None,
    managed_births: Mapping[UUID, ManagedBirthFacts],
    writes: HostLocalWrites,
) -> UUID | None:
    if isinstance(target, str):
        with suppress(ValueError):
            parsed = UUID(target)
            if parsed in provider_roster:
                return parsed
            with suppress(NotCurrentHostError):
                if writes.read_route_snapshot(parsed).host_node == writes.node.local_node:
                    return parsed
            return None
    alias = try_parse_agent_alias(target)
    if alias is None or alias > 2**63 - 1:
        return None
    candidates = {uid for uid, birth in managed_births.items() if birth.alias == alias}
    if aliases is not None and (found := aliases.by_alias.get(alias)) is not None:
        candidates.add(found)
    if (
        birth_service is not None
        and (found := birth_service.lookup(alias)) is not None
        and found in provider_roster
    ):
        candidates.add(found)
    if len(candidates) > 1:
        raise AmbiguousAgentAliasError(alias, sorted(map(str, candidates)))
    return next(iter(candidates), None)


class HostScheduleSubscriptionMixin:
    __slots__ = ()
    local_node: str
    clock: Callable[[], datetime]
    allocate_uuid: Callable[[], UUID]
    hub: EventHub
    loop: asyncio.AbstractEventLoop | None
    writes: HostLocalWrites

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]: ...
    def now_iso(self) -> str: ...
    def _cluster_alias_for(self, agent: UUID) -> int | None: ...

    async def create_subscription(
        self,
        agent_uuid: str,
        event_types: tuple[str, ...],
        delivery_mode: str,
        webhook_url: str | None,
        hmac_secret: str | None,
        *,
        client_id: str,
        subscription_id: str | None = None,
        expires_at: str | None = None,
        prev_secret_until: str | None = None,
    ) -> dict[str, object]:
        target_uuid = canonical_agent_uuid(agent_uuid)

        def run() -> dict[str, object]:
            with self.open_db() as conn:
                sub = mcp_subscriptions.create_subscription(
                    conn,
                    subscription_id=subscription_id or str(self.allocate_uuid()),
                    agent_uuid=target_uuid,
                    client_id=client_id,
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
                "agent_alias": self._cluster_alias_for(UUID(target_uuid)),
                "expires_at": sub.expires_at,
                "created_at": sub.created_at,
            }

        return await asyncio.to_thread(run)

    async def delete_subscription(self, subscription_id: str) -> bool:
        def run() -> bool:
            with self.open_db() as conn:
                return mcp_subscriptions.delete_subscription(conn, subscription_id)

        return await asyncio.to_thread(run)

    def list_targets_for(self, agent_uuid: str) -> tuple[SubscriptionTarget, ...]:
        target_uuid = canonical_agent_uuid(agent_uuid)
        with self.open_db(read_only=True) as conn:
            subs = mcp_subscriptions.list_subscriptions(conn, agent_uuid=target_uuid)
        return tuple(
            SubscriptionTarget(
                id=s.id,
                client_id=s.client_id,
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

    async def record_cloud_pull(
        self, client_id: str, agent: UUID, inbox_ids: Sequence[int]
    ) -> None:
        def run() -> None:
            with self.open_db() as conn:
                mcp_subscriptions.record_inbox_observations(
                    conn, client_id, str(agent), inbox_ids, pulled_at=self.now_iso()
                )

        await asyncio.to_thread(run)

    async def record_notification_delivery(
        self, event: WebhookEvent, target: SubscriptionTarget
    ) -> None:
        client_id = target.client_id
        inbox_id = event.payload.get("inbox_id")
        if client_id is None or not isinstance(inbox_id, int):
            return

        def run() -> None:
            with self.open_db() as conn:
                mcp_subscriptions.record_inbox_observations(
                    conn,
                    client_id,
                    event.agent_uuid,
                    (inbox_id,),
                    webhook_delivered_at=self.now_iso(),
                )

        await asyncio.to_thread(run)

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
            self.hub.nudge(agent_uuid)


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
