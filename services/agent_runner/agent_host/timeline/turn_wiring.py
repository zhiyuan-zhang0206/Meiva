from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial

from base.agents.runtime_events.timing import ObservationLedger
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import Clock
from base.db.transaction import AsyncConnectionSource
from base.events.live.bus import EventBus
from base.events.live.publisher import AgentEventPublisher
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.native_process.turn_identity import HostedTurnResources
from services.agent_runner.agent_host.runtime_timeline import active_scope
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts, NativeDrafts


@dataclass(frozen=True)
class TurnLiveWiring:
    publisher: AgentEventPublisher
    native_drafts: NativeDrafts | None
    external_drafts: ExternalDrafts | None
    recover: Callable[[], Awaitable[None]]

    def close_open_blocks(self) -> None:
        if self.native_drafts is not None:
            _ = self.native_drafts.close_open_blocks(self.publisher.emit)
        if self.external_drafts is not None:
            _ = self.external_drafts.close_open_blocks()

    @asynccontextmanager
    async def lifetime(self) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            if self.native_drafts is not None:
                await self.native_drafts.finish()
            if self.external_drafts is not None:
                await self.external_drafts.finish(force=True)
            await self.recover()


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
    recover: Callable[[], Awaitable[None]],
    publish_timeline_head: Callable[[int, int], Awaitable[None]] | None,
) -> TurnLiveWiring:
    lease = incarnation.write_lease
    native_drafts: NativeDrafts | None = None
    if resources is not None and lease is not None and lease.harness == "meiva":
        async with control_pool.connection() as conn:
            scope = await active_scope(conn, incarnation.agent_id, delivery_mode)
        if scope is not None:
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
            recover=recover,
        )
        if harness is not Harness.MEIVA
        else None
    )
    return TurnLiveWiring(
        publisher=publisher,
        native_drafts=native_drafts,
        external_drafts=external_drafts,
        recover=recover,
    )
