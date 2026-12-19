"""Startup record-tail projection for the per-Agent delivery loop."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import datetime
from uuid import UUID

from base.clock import Clock
from base.lm.pricing import PriceBook
from services.agent_runner.agent_host.invocation.host_local import (
    HarnessOutcomeStatus,
    HarnessTurnOutcome,
    HostLocalWrites,
    client_owned_home,
    require_managed,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    ProjectedTurnStatus,
    ProjectionGap,
    TurnObservation,
)
from services.agent_runner.agent_host.invocation.settlement.delivery_evidence import (
    build_projection_plans,
    with_times,
)
from services.agent_runner.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    write_projection,
)
from services.agent_runner.agent_host.invocation.settlement.delivery_store import (
    read_delivery_batches,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    read_inbox_operation_ids,
    read_projected_turn,
    record_projection_gap,
)

from .delivery_reads import meiva_evidence

type ProfileFor = Callable[[UUID, str], RecordProfile | None]
type StartupObservations = Callable[
    [UUID, tuple[str, ...]],
    tuple[tuple[TurnObservation, ...], tuple[ProjectionGap, ...]],
]


async def recover_startup(
    writes: HostLocalWrites,
    clock: Clock,
    profile_for: ProfileFor,
    prices: PriceBook | None,
    startup_observations: StartupObservations,
    agent: UUID,
) -> None:
    """Project closed record turns at startup, then let the loop redeliver the rest."""
    keys = await asyncio.to_thread(startup_keys, writes, agent)
    if keys is None:
        return
    observations, gaps = await asyncio.to_thread(startup_observations, agent, keys)
    if observations or gaps:
        await asyncio.to_thread(
            record_startup,
            writes,
            clock,
            profile_for,
            prices,
            agent,
            observations,
            gaps,
        )
    writes.waker.wake(agent)


def startup_keys(writes: HostLocalWrites, agent: UUID) -> tuple[str, ...] | None:
    with writes.local_turn_transaction(agent, write=False) as (conn, authority):
        if not authority.writable or client_owned_home(conn):
            return None
        return tuple(dict.fromkeys((*read_inbox_operation_ids(conn), *read_delivery_batches(conn))))


def record_startup(
    writes: HostLocalWrites,
    clock: Clock,
    profile_for: ProfileFor,
    prices: PriceBook | None,
    agent: UUID,
    observations: Sequence[TurnObservation],
    gaps: Sequence[ProjectionGap],
) -> None:
    now: datetime = clock.now()

    def required_profile(agent_id: UUID, harness: str) -> RecordProfile:
        found = profile_for(agent_id, harness)
        if found is None:
            raise ValueError(f"No delivery record profile for harness {harness!r}")
        return found

    with writes.local_turn_transaction(agent, write=False) as (conn, _):
        pending = tuple(
            observation
            for observation in observations
            if (existing := read_projected_turn(conn, observation.turn_key)) is None
            or existing.status is ProjectedTurnStatus.INTERRUPTED
        )
        if pending:
            outcome = HarnessTurnOutcome(
                HarnessOutcomeStatus.COMPLETED,
                pending[0].result.harness,
            )
            plans, plan_gaps = build_projection_plans(
                conn,
                agent,
                pending,
                outcome=outcome,
                profile_for=required_profile,
                meiva_evidence=meiva_evidence,
                now=now,
                prices=prices,
            )
        else:
            plans, plan_gaps = [], []
    all_gaps = (*gaps, *plan_gaps)
    with writes.local_turn_transaction(agent, write=True) as (conn, authority):
        if not authority.writable:
            return
        require_managed(conn)
        for (
            observation,
            profile,
            work,
            has_reply,
            reply_mode,
            usage,
            _invalid_visibility,
            _last_inbox_id,
        ) in plans:
            enriched = with_times(observation, now, now)
            _ = write_projection(
                conn,
                enriched,
                profile=profile,  # pyright: ignore[reportArgumentType]
                now=now,
                work_steps=work,  # pyright: ignore[reportArgumentType]
                has_reply=has_reply,
                reply_mode=reply_mode,  # pyright: ignore[reportArgumentType]
                usage_rows=usage,  # pyright: ignore[reportArgumentType]
            )
        for gap in all_gaps:
            record_projection_gap(conn, gap)
