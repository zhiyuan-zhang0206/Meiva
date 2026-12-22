"""Project durable provider evidence at startup and while a session is active."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from sqlite3 import Connection
from uuid import UUID

from base.agents.messages.envelope import sender_class
from base.agents.messages.reply_intent import REPLY_VISIBILITY_RESEND
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.clock import Clock
from base.host.boundary.untyped import object_of
from base.lm.pricing import PriceBook
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
    client_owned_home,
    inbound_source,
    require_managed,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurnStatus,
    ProjectionGap,
    RecordScan,
    TurnObservation,
    projection_gap,
)
from meiva_meta_harness.agent_host.invocation.provider.record_analysis import (
    RecordAnalysisBatch,
    load_record_analysis,
)
from meiva_meta_harness.agent_host.invocation.provider.usage_record import HostUsageRow
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    TurnEvidencePlan,
    plan_turn_evidence,
    write_projection,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import resolve_members
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn,
    read_projected_turn_for_inbox,
    read_projected_turn_inputs,
    record_input_keys,
    record_projection_gap,
)
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact
from meiva_meta_harness.domain.timeline.visibility import evaluate_item_visibility

from ..interactions.usage_ledger import default_price_book, price_meiva_call

_REPLAY_CHUNK_SIZE = 32

type ProfileFor = Callable[[UUID, str], RecordProfile | None]
type StartupObservations = Callable[
    [UUID, tuple[str, ...], RecordAnalysisBatch],
    RecordScan,
]


@dataclass(frozen=True, slots=True)
class ProjectedCommit:
    observation: TurnObservation
    inbox_ids: tuple[int, ...]
    usage_rows: tuple[HostUsageRow, ...]
    invalid_visibility: bool


@dataclass(frozen=True, slots=True)
class ObservationCommit:
    turns: tuple[ProjectedCommit, ...] = ()
    gaps: tuple[ProjectionGap, ...] = ()


async def recover_startup(
    writes: HostLocalWrites,
    clock: Clock,
    profile_for: ProfileFor,
    prices: PriceBook | None,
    startup_observations: StartupObservations,
    agent: UUID,
) -> ObservationCommit:
    """Project the existing durable record before offering unconsumed input."""
    keys = await asyncio.to_thread(startup_keys, writes, agent)
    if keys is None:
        return ObservationCommit()
    analyses = RecordAnalysisBatch(load_record_analysis)
    scan = await asyncio.to_thread(startup_observations, agent, keys, analyses)
    committed = await record_observations(
        writes, clock, profile_for, prices, agent, scan.turns, scan.gaps, analyses=analyses
    )
    writes.waker.wake(agent)
    return committed


def startup_keys(writes: HostLocalWrites, agent: UUID) -> tuple[str, ...] | None:
    with writes.local_turn_transaction(agent, write=False) as (conn, authority):
        if not authority.writable or client_owned_home(conn):
            return None
        return record_input_keys(conn)


def _prior_usage_inbox(conn: Connection) -> int:
    match object_of(
        conn.execute("SELECT COALESCE(MAX(inbox_id), 0) FROM host_projected_turn_inputs").fetchone
    ):
        case (int() as inbox_id,):
            return inbox_id
        case _:
            raise ValueError("Malformed projected usage attribution")


def _evidence_plan(
    profile: RecordProfile,
    observation: TurnObservation,
    inbox_ids: tuple[int, ...],
    primary: int,
    now: datetime,
    prices: PriceBook | None,
    analyses: RecordAnalysisBatch,
    input_keys: Callable[[], tuple[str, ...]],
) -> TurnEvidencePlan:
    if observation.status is not ProjectedTurnStatus.COMPLETED:
        return TurnEvidencePlan(work_steps=(), has_reply=False, reply_mode="prefix", usage_rows=())
    if profile.harness == "meiva":
        return _meiva_evidence_plan(observation, inbox_ids, primary, prices, profile.fallback_model)
    return plan_turn_evidence(
        profile,
        observation,
        analyses=analyses,
        input_keys=input_keys,
        primary_inbox_id=primary,
        now=now,
        prices=prices,
    )


def _meiva_evidence_plan(
    observation: TurnObservation,
    inbox_ids: tuple[int, ...],
    primary: int,
    prices: PriceBook | None,
    fallback_model: str | None,
) -> TurnEvidencePlan:
    committed = observation.committed
    if committed is None:
        raise ValueError("Meiva Harness projection requires committed wire evidence")
    if any(
        item.inbox_id is not None and item.inbox_id not in inbox_ids for item in committed.inputs
    ):
        raise ValueError("Meiva Harness committed inbox differs from the host delivery")
    book = default_price_book() if prices is None else prices
    usage = tuple(
        price_meiva_call(
            call,
            inbox_id=call.inbox_id or primary,
            prices=book,
            fallback_model=fallback_model,
        )
        for call in committed.usage
    )
    work = tuple(
        item
        for item in committed.items
        if item.kind in ("reasoning", "tool_call", "tool_call_output", "system_note")
        or (item.kind == "assistant_message" and not evaluate_item_visibility(item).user_facing)
    )
    return TurnEvidencePlan(work, committed.reply is not None, "naive", usage, committed.reply)


def _observation_gap(observation: TurnObservation, detail: str, now: datetime) -> ProjectionGap:
    return projection_gap(
        observation.result.harness,
        observation.result.session_id,
        f"record:{observation.turn_key}",
        detail,
        now,
    )


def _closed_owner(conn: Connection, inbox_id: int) -> bool:
    owner = read_projected_turn_for_inbox(conn, inbox_id)
    return owner is not None and owner.status is not ProjectedTurnStatus.INTERRUPTED


def _already_projected(
    conn: Connection, observation: TurnObservation, inbox_ids: tuple[int, ...]
) -> bool:
    """A closed projected turn owns its inputs: a record turn is already projected when its
    canonical turn is closed, or when every input it names already belongs to a closed turn.
    A record re-read may split one delivered batch across several turns; that later
    partition is not new evidence."""
    previous = read_projected_turn(conn, observation.turn_key)
    if previous is None:
        return bool(inbox_ids) and all(_closed_owner(conn, inbox_id) for inbox_id in inbox_ids)
    if previous.status is ProjectedTurnStatus.INTERRUPTED:
        return False
    if observation.status is not ProjectedTurnStatus.INTERRUPTED and (
        previous.status != observation.status
        or previous.result != observation.result
        or (previous.origin != observation.origin and observation.result.harness != "codex")
        or not set(inbox_ids) <= set(read_projected_turn_inputs(conn, previous.turn_key))
    ):
        raise ValueError("Closed record contradicts its canonical turn projection")
    return True


def _stage_reply_correction(
    conn: Connection, writes: HostLocalWrites, agent: UUID, inbox_id: int
) -> None:
    inbound = read_inbound_fact(conn, agent, inbox_id)
    if inbound is None or sender_class(inbound_source(inbound)) != "user":
        return
    _ = writes.stage_inbound(
        conn,
        InboundRequest(
            agent=agent,
            principal=OriginPrincipal("system"),
            operation_key=OperationKey(f"reply-visibility:{inbound.receipt.inbox_operation_id}"),
            kind=InboxKind.REPLY_VISIBILITY,
            content=REPLY_VISIBILITY_RESEND,
        ),
        target=agent,
    )


def _commit_projection(
    writes: HostLocalWrites,
    agent: UUID,
    observation: TurnObservation,
    profile: RecordProfile,
    now: datetime,
    prices: PriceBook | None,
    analyses: RecordAnalysisBatch,
) -> ProjectedCommit | None:
    with writes.local_turn_transaction(agent, write=False) as (conn, authority):
        members = resolve_members(conn, observation)
        if not authority.writable or _already_projected(conn, observation, members):
            return None
        primary = members[0] if members else _prior_usage_inbox(conn)
    plan = _evidence_plan(
        profile,
        observation,
        members,
        primary,
        now,
        prices,
        analyses,
        partial(_input_keys, writes, agent),
    )
    if plan.evidence_error is not None:
        raise ValueError(plan.evidence_error)
    with writes.local_turn_transaction(agent, write=True) as (conn, authority):
        if not authority.writable or _already_projected(conn, observation, members):
            return None
        require_managed(conn)
        _ = write_projection(
            conn,
            observation,
            profile=profile,
            now=now,
            work_steps=plan.work_steps,
            has_reply=plan.has_reply,
            reply_mode=plan.reply_mode,
            reply_text=plan.reply_text,
            usage_rows=plan.usage_rows,
        )
        if plan.invalid_visibility and members:
            _stage_reply_correction(conn, writes, agent, members[-1])
    return ProjectedCommit(observation, members, plan.usage_rows, plan.invalid_visibility)


def _input_keys(writes: HostLocalWrites, agent: UUID) -> tuple[str, ...]:
    with writes.local_turn_transaction(agent, write=False) as (conn, _):
        return record_input_keys(conn)


def _record_chunk(
    writes: HostLocalWrites,
    now: datetime,
    profile_for: ProfileFor,
    prices: PriceBook | None,
    agent: UUID,
    observations: Sequence[TurnObservation],
    analyses: RecordAnalysisBatch,
) -> ObservationCommit:
    committed: list[ProjectedCommit] = []
    all_gaps: list[ProjectionGap] = []
    for observed in observations:
        profile = profile_for(agent, observed.result.harness)
        if profile is None:
            raise ValueError(f"No delivery record profile for harness {observed.result.harness!r}")
        try:
            projected = _commit_projection(writes, agent, observed, profile, now, prices, analyses)
        except (OSError, RuntimeError, ValueError) as error:
            all_gaps.append(_observation_gap(observed, str(error), now))
        else:
            if projected is not None:
                committed.append(projected)
    return ObservationCommit(tuple(committed), tuple(all_gaps))


def _record_gaps(writes: HostLocalWrites, agent: UUID, gaps: Sequence[ProjectionGap]) -> None:
    with writes.local_turn_transaction(agent, write=True) as (conn, authority):
        if authority.writable:
            require_managed(conn)
            for gap in gaps:
                record_projection_gap(conn, gap)


async def record_observations(
    writes: HostLocalWrites,
    clock: Clock,
    profile_for: ProfileFor,
    prices: PriceBook | None,
    agent: UUID,
    observations: Sequence[TurnObservation],
    gaps: Sequence[ProjectionGap],
    *,
    analyses: RecordAnalysisBatch | None = None,
) -> ObservationCommit:
    """Commit in record order, yielding between bounded groups of turn transactions."""
    cache = RecordAnalysisBatch(load_record_analysis) if analyses is None else analyses
    now = clock.now()
    committed: list[ProjectedCommit] = []
    all_gaps = list(gaps)
    for start in range(0, len(observations), _REPLAY_CHUNK_SIZE):
        result = await asyncio.to_thread(
            _record_chunk,
            writes,
            now,
            profile_for,
            prices,
            agent,
            observations[start : start + _REPLAY_CHUNK_SIZE],
            cache,
        )
        committed.extend(result.turns)
        all_gaps.extend(result.gaps)
        await asyncio.sleep(0)
    await asyncio.to_thread(cache.clear)
    for start in range(0, len(all_gaps), _REPLAY_CHUNK_SIZE):
        await asyncio.to_thread(
            _record_gaps, writes, agent, all_gaps[start : start + _REPLAY_CHUNK_SIZE]
        )
        await asyncio.sleep(0)
    return ObservationCommit(tuple(committed), tuple(all_gaps))
