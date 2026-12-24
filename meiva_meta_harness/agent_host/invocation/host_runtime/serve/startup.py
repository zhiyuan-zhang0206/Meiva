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
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
    inbound_source,
    require_host_runner,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurnStatus,
    ProjectionGap,
    TurnObservation,
    projection_gap,
)
from meiva_meta_harness.agent_host.invocation.provider.record_analysis import (
    RecordAnalysisBatch,
    load_record_analysis,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    TurnEvidencePlan,
    observed_turn,
    plan_turn_evidence,
    write_projection,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    delivered_members,
    resolve_members,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    later_turn_place,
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

_REPLAY_CHUNK_SIZE = 32

type ProfileFor = Callable[[UUID, str], RecordProfile | None]


@dataclass(frozen=True, slots=True)
class ProjectedCommit:
    observation: TurnObservation
    inbox_ids: tuple[int, ...]
    invalid_visibility: bool


@dataclass(frozen=True, slots=True)
class ObservationCommit:
    turns: tuple[ProjectedCommit, ...] = ()
    gaps: tuple[ProjectionGap, ...] = ()


def startup_keys(writes: HostLocalWrites, agent: UUID) -> tuple[str, ...] | None:
    with writes.local_turn_transaction(agent, write=False) as (conn, hosted):
        if hosted.runner is not Runner.HOST:
            return None
        return record_input_keys(conn)


def _evidence_plan(
    profile: RecordProfile,
    observation: TurnObservation,
    inbox_ids: tuple[int, ...],
    analyses: RecordAnalysisBatch,
    input_keys: Callable[[], tuple[str, ...]],
) -> TurnEvidencePlan:
    if observation.status is not ProjectedTurnStatus.COMPLETED:
        return TurnEvidencePlan(work_steps=(), has_reply=False, reply_mode="prefix")
    if profile.harness == "meiva":
        return _meiva_evidence_plan(observation, inbox_ids)
    return plan_turn_evidence(
        profile,
        observation,
        analyses=analyses,
        input_keys=input_keys,
    )


def _meiva_evidence_plan(
    observation: TurnObservation, inbox_ids: tuple[int, ...]
) -> TurnEvidencePlan:
    committed = observation.committed
    if committed is None:
        raise ValueError("Meiva Harness projection requires committed wire evidence")
    if any(
        item.inbox_id is not None and item.inbox_id not in inbox_ids for item in committed.inputs
    ):
        raise ValueError("Meiva Harness committed inbox differs from the host delivery")
    work = tuple(item for item in committed.items if item.kind != "user_message")
    return TurnEvidencePlan(work, committed.reply is not None, "naive", committed.reply)


def _observation_gap(observation: TurnObservation, detail: str, now: datetime) -> ProjectionGap:
    return projection_gap(
        observation.result.harness,
        observation.result.session_id,
        f"record:{observation.turn_key}",
        detail,
        now,
        input_keys=observation.input_keys,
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
    partition is not new evidence.

    An interrupted turn can still change, for example when its session goes on with it. It is
    already projected as long as the record says the same about it: every read of the record
    brings it again, and writing it again would move all the rows after it."""
    previous = read_projected_turn(conn, observation.turn_key)
    if previous is None:
        return bool(inbox_ids) and all(_closed_owner(conn, inbox_id) for inbox_id in inbox_ids)
    if previous.status is ProjectedTurnStatus.INTERRUPTED:
        return previous == observed_turn(observation) and inbox_ids == read_projected_turn_inputs(
            conn, previous.turn_key
        )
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
    analyses: RecordAnalysisBatch,
) -> ProjectedCommit | None:
    with writes.local_turn_transaction(agent, write=False) as (conn, _):
        members = resolve_members(conn, observation)
        if _already_projected(conn, observation, members):
            return None
        delivered = delivered_members(conn, observation)
    plan = _evidence_plan(
        profile,
        observation,
        delivered,
        analyses,
        partial(_input_keys, writes, agent),
    )
    if plan.evidence_error is not None:
        raise ValueError(plan.evidence_error)
    with writes.local_turn_transaction(agent, write=True) as (conn, hosted):
        if _already_projected(conn, observation, members):
            return None
        require_host_runner(hosted)
        place = later_turn_place(conn, observation.turn_key, observation.ended_at)
        _ = write_projection(
            conn,
            observation,
            profile=profile,
            now=now,
            work_steps=plan.work_steps,
            has_reply=plan.has_reply,
            reply_mode=plan.reply_mode,
            reply_text=plan.reply_text,
            before_seq=place,
        )
        # Nobody waits for the reply of a turn that a later one already followed.
        if plan.invalid_visibility and members and place is None:
            _stage_reply_correction(conn, writes, agent, members[-1])
    return ProjectedCommit(observation, members, plan.invalid_visibility)


def _input_keys(writes: HostLocalWrites, agent: UUID) -> tuple[str, ...]:
    with writes.local_turn_transaction(agent, write=False) as (conn, _):
        return record_input_keys(conn)


def _new_turns(
    writes: HostLocalWrites, agent: UUID, observations: Sequence[TurnObservation]
) -> tuple[TurnObservation, ...]:
    """The turns of a record that are not projected yet.

    One read answers for all of them: a record names every turn of its session, and each read
    opens the databases, for which SQLite writes even when nothing changed."""

    def is_new(conn: Connection, observation: TurnObservation) -> bool:
        try:
            members = resolve_members(conn, observation)
            return not _already_projected(conn, observation, members)
        except (RuntimeError, ValueError):
            return True  # Its own commit meets the same error and records it as a gap.

    if not observations:
        return ()
    with writes.local_turn_transaction(agent, write=False) as (conn, _):
        return tuple(observed for observed in observations if is_new(conn, observed))


def _record_chunk(
    writes: HostLocalWrites,
    now: datetime,
    profile_for: ProfileFor,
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
            projected = _commit_projection(writes, agent, observed, profile, now, analyses)
        except (OSError, RuntimeError, ValueError) as error:
            all_gaps.append(_observation_gap(observed, str(error), now))
        else:
            if projected is not None:
                committed.append(projected)
    return ObservationCommit(tuple(committed), tuple(all_gaps))


def _record_gaps(writes: HostLocalWrites, agent: UUID, gaps: Sequence[ProjectionGap]) -> None:
    with writes.local_turn_transaction(agent, write=True) as (conn, hosted):
        require_host_runner(hosted)
        for gap in gaps:
            record_projection_gap(conn, gap)


async def record_observations(
    writes: HostLocalWrites,
    clock: Clock,
    profile_for: ProfileFor,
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
    new = await asyncio.to_thread(_new_turns, writes, agent, observations)
    for start in range(0, len(new), _REPLAY_CHUNK_SIZE):
        result = await asyncio.to_thread(
            _record_chunk,
            writes,
            now,
            profile_for,
            agent,
            new[start : start + _REPLAY_CHUNK_SIZE],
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
