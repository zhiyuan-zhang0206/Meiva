from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, suppress
from datetime import datetime
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.host.self_capability import canonical_agent_uuid
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.browser_http.external_mcp import EventHub, SubscriptionTarget, WebhookEvent

from ...host_db import mcp_subscriptions
from ...host_db.agent_numbers import AgentNumbers


class HostScheduleSubscriptionMixin:
    __slots__ = ()
    local_node: str
    clock: Callable[[], datetime]
    allocate_uuid: Callable[[], UUID]
    hub: EventHub
    loop: asyncio.AbstractEventLoop | None
    writes: HostLocalWrites
    numbers: AgentNumbers

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]: ...
    def now_iso(self) -> str: ...
    async def has_mcp_inbox(self, agent_uuid: str) -> bool: ...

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
                "agent_alias": self.numbers.number(UUID(target_uuid)),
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

    async def record_contact(self, agent_uuid: str) -> None:
        """Remember when a Cloud Personal Agent acted as itself; nothing else shows it is there."""
        if not await self.has_mcp_inbox(agent_uuid):
            return

        def run() -> None:
            with self.open_db() as conn:
                mcp_subscriptions.record_agent_contact(
                    conn, canonical_agent_uuid(agent_uuid), self.now_iso()
                )

        await asyncio.to_thread(run)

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
