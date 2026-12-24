"""Project durable provider evidence at startup and while a session is active."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from sqlite3 import Connection
from uuid import UUID

from base.agents.messages.reply_intent import REPLY_INVISIBLE_RESEND, REPLY_VISIBILITY_RESEND
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.clock import Clock
from base.log import logger
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
    inbound_received_at,
    require_host_runner,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurn,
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
    ReplyFault,
    TurnEvidencePlan,
    external_evidence,
    meiva_evidence,
    observed_turn,
    plan_turn_evidence,
    show_turn,
    write_projection,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    delivered_members,
    resolve_members,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import read_open_turn
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    has_later_turn,
    mark_published,
    read_projected_turn,
    read_projected_turn_for_inbox,
    read_projected_turn_inputs,
    record_input_keys,
    unpublished_turns,
)
from meiva_meta_harness.agent_host.invocation.settlement.settled_input import (
    settled_inputs_shown_as_waiting,
    show_settled_inputs,
)
from meiva_meta_harness.agent_host.invocation.settlement.timeline_display import (
    NotShown,
    close_open_rows,
    open_rows,
)
from meiva_meta_harness.agent_host.invocation.settlement.turn_rows import record_projection_gap
from meiva_meta_harness.domain.inbox.awaited_reply import awaits_reply
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import HostInboundFact, read_inbound_fact
from meiva_meta_harness.domain.to_user.questions import last_asked_at

_REPLAY_CHUNK_SIZE = 32
_RESEND = {
    ReplyFault.UNMARKED: REPLY_VISIBILITY_RESEND,
    ReplyFault.INVISIBLE: REPLY_INVISIBLE_RESEND,
}

type ProfileFor = Callable[[UUID, str], RecordProfile | None]


@dataclass(frozen=True, slots=True)
class ProjectedCommit:
    observation: TurnObservation
    inbox_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class ObservationCommit:
    turns: tuple[ProjectedCommit, ...] = ()
    gaps: tuple[ProjectionGap, ...] = ()


def startup_keys(writes: HostLocalWrites, agent: UUID) -> tuple[str, ...] | None:
    with writes.local_turn_transaction(agent, write=False) as (conn, hosted):
        if hosted.runner is not Runner.HOST:
            return None
        return record_input_keys(conn)


def _check_committed_inputs(observation: TurnObservation, inbox_ids: tuple[int, ...]) -> None:
    committed = observation.committed
    if committed is not None and any(
        item.inbox_id is not None and item.inbox_id not in inbox_ids for item in committed.inputs
    ):
        raise ValueError("Meiva Harness committed inbox differs from the host delivery")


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
        if observation.status is ProjectedTurnStatus.COMPLETED:
            _check_committed_inputs(observation, delivered_members(conn, observation))
    evidence = plan_turn_evidence(
        observed_turn(observation),
        lambda: (
            meiva_evidence(observation.committed)
            if profile.harness == "meiva"
            else external_evidence(
                profile,
                observed_turn(observation),
                observation.input_keys[0] if observation.input_keys else None,
                analyses=analyses,
                input_keys=partial(_input_keys, writes, agent),
            )
        ),
    )
    with writes.local_turn_transaction(agent, write=True) as (conn, hosted):
        if _already_projected(conn, observation, members):
            return None
        require_host_runner(hosted)
        shown = write_projection(conn, observation, evidence, now=now)
        # Whether the user still lacks a reply is known between two turns: another may have begun,
        # or stand behind this one in the record.
        if (
            evidence.fault is not None
            and not isinstance(shown, NotShown)
            and not _awaited_inputs(conn, agent, shown)
        ):
            _ = mark_published(conn, shown)
    return ProjectedCommit(observation, members)


@contextmanager
def _between_turns(
    writes: HostLocalWrites, agent: UUID, publishing: Callable[[], bool]
) -> Generator[Connection | None]:
    """A write transaction for rows of the past, or None while a turn runs.

    The row of a turn that begins meanwhile is only written after this transaction."""
    with writes.local_turn_transaction(agent, write=True) as (conn, hosted):
        between = hosted.runner is Runner.HOST and not publishing() and read_open_turn(conn) is None
        yield conn if between else None


def _correct_reply(
    writes: HostLocalWrites,
    agent: UUID,
    turn: ProjectedTurn,
    evidence: TurnEvidencePlan,
    fault: ReplyFault,
    publishing: Callable[[], bool],
    given: Collection[int],
    *,
    shown: bool,
) -> None:
    """Ask the Agent once to send the user a reply that did not reach them.

    The turn is settled already, so a request that cannot be written waits for the next catch-up,
    and so does one that a new turn comes before. With it, a turn whose rows are `shown` has nothing
    left to publish."""
    asked = False
    with _between_turns(writes, agent, publishing) as conn:
        if conn is not None:
            asked = _stage_correction(conn, writes, agent, turn, fault, given)
            if shown:
                _ = mark_published(conn, turn)
    if asked:
        logger.warning(
            "Turn {turn} left the user without a reply ({fault}, {rewritten_notes} rewritten notes)",
            event="reply_not_shown",
            agent_id=str(agent),
            harness=turn.result.harness,
            turn=turn.turn_key,
            fault=fault.value,
            rewritten_notes=evidence.rewritten_notes,
        )


def _awaited_inputs(conn: Connection, agent: UUID, turn: ProjectedTurn) -> list[HostInboundFact]:
    """The messages the turn took that the user waits for an answer to."""
    inputs = (
        read_inbound_fact(conn, agent, inbox_id)
        for inbox_id in read_projected_turn_inputs(conn, turn.turn_key)
    )
    return [
        inbound
        for inbound in inputs
        if inbound is not None and awaits_reply(inbound.kind, inbound.payload_json)
    ]


def _stage_correction(
    conn: Connection,
    writes: HostLocalWrites,
    agent: UUID,
    turn: ProjectedTurn,
    fault: ReplyFault,
    given: Collection[int],
) -> bool:
    """Whether the Agent is asked now. The request itself comes from the system, so the turn that
    answers it is never asked again."""
    # A turn that another Host process ran is history: it may be months old, or from another machine.
    waiting = [
        inbound
        for inbound in _awaited_inputs(conn, agent, turn)
        if inbound.receipt.inbox_id in given
    ]
    # Nobody waits for the reply of a turn that a later one already followed.
    if not waiting or has_later_turn(conn, turn):
        return False
    if fault is ReplyFault.INVISIBLE and _asked_user(conn, turn, waiting[0]):
        return False
    request = InboundRequest(
        agent=agent,
        principal=OriginPrincipal("system"),
        operation_key=OperationKey(f"reply-visibility:{waiting[-1].receipt.inbox_operation_id}"),
        kind=InboxKind.REPLY_VISIBILITY,
        content=_RESEND[fault],
    )
    return writes.stage_inbound(conn, request, target=agent).inserted


def _asked_user(conn: Connection, turn: ProjectedTurn, first: HostInboundFact) -> bool:
    """Whether the Agent asked the user something since the turn began, or since the `first` message
    arrived when the record gives no time.

    No turn follows this one, so a question that recent belongs to it."""
    began = (
        inbound_received_at(conn, first.receipt.inbox_id)
        if turn.started_at is None
        else datetime.fromisoformat(turn.started_at)
    )
    asked = last_asked_at(conn)
    return asked is not None and began is not None and asked >= began


def _unshown(writes: HostLocalWrites, agent: UUID) -> tuple[bool, tuple[ProjectedTurn, ...]]:
    """Whether a row shows as open or waiting what may be over, and the turns with something to
    publish."""
    with writes.local_turn_transaction(agent, write=False) as (conn, hosted):
        if hosted.runner is not Runner.HOST:
            return False, ()
        unfinished = bool(open_rows(conn)) or bool(settled_inputs_shown_as_waiting(conn))
        return unfinished, unpublished_turns(conn)


def _publish_late(
    writes: HostLocalWrites,
    agent: UUID,
    now: datetime,
    turn: ProjectedTurn,
    evidence: TurnEvidencePlan,
    publishing: Callable[[], bool],
    given: Collection[int],
) -> bool:
    """Show one turn from evidence read before; False when a turn runs meanwhile."""
    with _between_turns(writes, agent, publishing) as conn:
        if conn is None:
            return False
        current = read_projected_turn(conn, turn.turn_key)
        if current is None or current.published or current != turn:
            return True
        shown = show_turn(conn, current, evidence, now=now)
    if evidence.fault is not None:
        _correct_reply(
            writes,
            agent,
            turn,
            evidence,
            evidence.fault,
            publishing,
            given,
            shown=not isinstance(shown, NotShown),
        )
    return True


async def catch_up_timeline(
    writes: HostLocalWrites,
    clock: Clock,
    agent: UUID,
    evidence_of: Callable[[ProjectedTurn, Callable[[], tuple[str, ...]]], TurnEvidencePlan],
    publishing: Callable[[], bool],
    given: Collection[int],
) -> bool:
    """Publish what the recorded turns still lack; whether there was anything.

    `given` are the inputs that this Host process gave to a session. Only a turn of theirs can be
    asked for a reply that the user did not see. What fails is raised once every turn had its try.

    Reading a record can be slow, so it holds no transaction. Only the short write needs the time
    between two turns: when the next one has begun, the rest waits until that ends. What is refused
    again stays recorded as lacking, so this can run any number of times."""
    unfinished, turns = await asyncio.to_thread(_unshown, writes, agent)
    now = clock.now()

    def finish_rows() -> None:
        with _between_turns(writes, agent, publishing) as conn:
            if conn is not None:
                close_open_rows(conn)
                show_settled_inputs(conn, now)

    if unfinished:
        await asyncio.to_thread(finish_rows)
    failed: list[Exception] = []
    for turn in turns:
        read = partial(evidence_of, turn, partial(_input_keys, writes, agent))
        evidence = await asyncio.to_thread(plan_turn_evidence, turn, read)
        try:
            between = await asyncio.to_thread(
                _publish_late, writes, agent, now, turn, evidence, publishing, given
            )
        except Exception as error:
            error.add_note(f"while publishing turn {turn.turn_key}")
            failed.append(error)
        else:
            if not between:
                break
    if failed:
        raise ExceptionGroup("Some turns could not be published", failed)
    return unfinished or bool(turns)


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
