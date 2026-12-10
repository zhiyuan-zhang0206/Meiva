from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from functools import partial

from base.agents.context import MeivaContext
from base.agents.runtime_events.timing import ObservationLedger
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import Clock
from base.db.transaction import AsyncConnectionSource
from base.events.live.bus import EventBus
from base.events.live.publisher import AgentEventPublisher
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.native_process.turn_identity import HostedTurnResources
from services.agent_runner.agent_host.runtime_timeline import (
    PendingTurnEnds,
    TimelineScope,
    active_scope,
)
from services.agent_runner.agent_host.timeline.drafts import (
    ExternalDrafts,
    LiveRecordIngest,
    NativeDrafts,
)


@dataclass(frozen=True)
class TurnLiveWiring:
    publisher: AgentEventPublisher
    native_drafts: NativeDrafts | None
    external_drafts: ExternalDrafts | None
    scope: TimelineScope | None

    def bind_context(self, ctx: MeivaContext) -> MeivaContext:
        drafts = self.external_drafts
        return replace(
            ctx,
            event_publisher=self.publisher,
            observe_external_timeline=drafts.observe if drafts is not None else None,
            flush_external_timeline=drafts.flush_completed if drafts is not None else None,
            seal_external_input_pickup=drafts.seal_external_input_pickup
            if drafts is not None
            else None,
            publish_external_input_pickup=drafts.publish_head if drafts is not None else None,
        )

    def close_open_blocks(self) -> None:
        if self.native_drafts is not None:
            _ = self.native_drafts.close_open_blocks(self.publisher.emit)
        if self.external_drafts is not None:
            _ = self.external_drafts.close_open_blocks()

    @asynccontextmanager
    async def lifetime(self) -> AsyncGenerator[None]:
        try:
            yield
        except Exception:
            if self.external_drafts is not None and self.scope is not None:
                try:
                    await self.external_drafts.record_failure(self.scope)
                except Exception:
                    logger.opt(exception=True).warning("Could not record external turn failure")
            raise
        finally:
            if self.native_drafts is not None:
                await self.native_drafts.finish()
            if self.external_drafts is not None:
                await self.external_drafts.finish(force=True)


async def build_turn_live_wiring(
    *,
    control_pool: AsyncConnectionSource,
    incarnation: RuntimeIncarnation,
    resources: HostedTurnResources | None,
    harness: Harness,
    delivery_mode: UserDeliveryMode,
    bus: EventBus,
    clock: Clock,
    observations: ObservationLedger,
    pending_ends: PendingTurnEnds,
    ingest: LiveRecordIngest,
    publish_timeline_head: Callable[[int, int], Awaitable[None]] | None,
) -> TurnLiveWiring:
    lease = incarnation.write_lease
    native_drafts: NativeDrafts | None = None
    async with control_pool.connection() as conn:
        scope = await active_scope(conn, incarnation.agent_id, delivery_mode)
    if (
        resources is not None
        and lease is not None
        and lease.harness == "meiva"
        and scope is not None
    ):
        native_drafts = NativeDrafts(
            scope,
            lease,
            resources,
            agent_id=incarnation.agent_id,
            bus=bus,
            clock=clock,
            observations=observations,
        )
    publisher = AgentEventPublisher(
        bus.async_redis(),
        bus.channel,
        agent_id=incarnation.agent_id,
        auth_retry=bus.auth_retry,
        live_companion=native_drafts,
        flush_companion=native_drafts.flush_snapshot if native_drafts is not None else None,
    )
    if resources is not None and native_drafts is not None:
        resources.observe_claimed_input = partial(native_drafts.claim_input, enqueue=publisher.emit)
    external_drafts = (
        ExternalDrafts(
            control_pool,
            incarnation,
            delivery_mode,
            publisher.emit,
            publish_timeline_head,
            bus=bus,
            clock=clock,
            observations=observations,
            pending_ends=pending_ends,
            ingest=ingest,
            durable_input_pickups=True,
        )
        if harness is not Harness.MEIVA and scope is not None and scope.reference_ready
        else None
    )
    return TurnLiveWiring(
        publisher=publisher,
        native_drafts=native_drafts,
        external_drafts=external_drafts,
        scope=scope,
    )
