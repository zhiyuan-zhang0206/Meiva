"""Admission-free per-Agent delivery loop and in-memory active turn state.

Every incoming inbox message is enqueued in arrival order. A ``steer`` message also asks the
running harness to take ALL pending messages at its next tool-call boundary as one combined
``HarnessInput``; a ``queue`` message waits. With no running turn, or after a turn ends, all
pending messages start the next turn together in arrival order. Every delivery batch has one
deterministic key derived from its ordered member inbox row ids, durably recorded in
``host_delivery_batch`` so the projection maps every member row to its turn. A composer
``/compact`` row is delivered alone; an unacknowledged steer batch returns to pending.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from sqlite3 import Connection
from typing import Literal, Protocol
from uuid import UUID

from base.agents.context import HostedContext
from base.agents.history.runtime_locators import RecordHarness
from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import (
    InboundRequest,
    NotCurrentHostError,
)
from base.agents.inbox.sqlite_store import HostInboundFact, read_inbound_fact, read_inbound_facts
from base.api_contracts.agent_contract import Harness
from base.api_contracts.inbox_delivery import InboxDelivery
from base.clock import Clock
from base.lm.harness import HarnessQuotaExhaustedError
from base.lm.harness.session import BackgroundItem
from base.lm.pricing import PriceBook
from base.log import logger
from services.agent_runner.agent_host.invocation.host_local import (
    CHAT_INBOUND_KINDS,
    HARNESS_HANDOFF_KIND,
    QUOTA_RETRY_KIND,
    HarnessOutcomeStatus,
    HarnessSteering,
    HarnessTurn,
    HarnessTurnOutcome,
    HostLocalWrites,
    HostScopeCheck,
    PreviousTurn,
    SenderLookup,
    client_owned_home,
    inbound_content,
    is_compact_composer_command,
    is_quota_warning,
    require_managed,
)
from services.agent_runner.agent_host.invocation.host_turn_store import (
    has_turn_schema,
    read_turn,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostAgyStopWithoutProjectionError,
    HostTurnContractError,
    HostTurnInterruptedError,
    HostTurnNotFoundError,
    HostTurnNotSubmittedError,
    HostTurnOutcomeUnknownError,
    HostTurnRecord,
    HostTurnStatus,
    ProjectionGap,
    TurnObservation,
    projection_gap,
)
from services.agent_runner.agent_host.invocation.provider.reply_stream import VisibleDraft
from services.agent_runner.agent_host.invocation.provider.usage_record import HostUsageRow
from services.agent_runner.agent_host.invocation.settlement.delivery_evidence import (
    build_projection_plans,
    normalize_observations,
    record_stop_note,
    stage_quota_retry,
    with_times,
)
from services.agent_runner.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    write_projection,
)
from services.agent_runner.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    read_delivery_interrupt,
    record_delivery_batch,
    record_delivery_interrupt,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
    record_projection_gap,
)
from services.agent_runner.agent_host.invocation.settlement.recovery import (
    stage_delivery_reply_correction,
)

from .delivery_reads import (
    meiva_evidence,
    previous_turn,
    read_latest_reply,
    read_reply,
)

_PAGE = 128
_DELIVERABLE_KINDS = CHAT_INBOUND_KINDS | {"message"}


class AgentDriver(Protocol):
    async def run_turn(
        self,
        request: HarnessTurn,
        *,
        draft: VisibleDraft | None = None,
        on_work_step: Callable[[TimelineItem, int | None], None] | None = None,
    ) -> HarnessTurnOutcome: ...

    def interrupt(self, agent: UUID) -> bool: ...

    def stopped_work(self, agent: UUID) -> tuple[str, ...]: ...

    def schedule_work(self, agent: UUID) -> tuple[BackgroundItem, ...]: ...


@dataclass(slots=True)
class _Active:
    turn: HarnessTurn
    started_at: datetime
    task: asyncio.Task[None] | None = None
    cancel_requested: bool = False
    shutdown: bool = False
    accepted_keys: list[str] = field(default_factory=list)
    batches: list[HarnessTurn] = field(default_factory=list)
    in_flight: dict[str, HarnessTurn] = field(default_factory=dict)
    last_outcome: HarnessTurnOutcome | None = None
    work: tuple[tuple[int, TimelineItem], ...] = ()


@dataclass(slots=True)
class _AgentState:
    pending: list[HostInboundFact] = field(default_factory=list)
    active: _Active | None = None
    cursor: int = 0
    steering_wake: asyncio.Event = field(default_factory=asyncio.Event)
    flush_requested: bool = False
    handoff: HostInboundFact | None = None
    handoff_wake: bool = False


class DeliveryService:
    def __init__(
        self,
        writes: HostLocalWrites,
        clock: Clock,
        driver: AgentDriver,
        *,
        profiles: Callable[[UUID, str], RecordProfile | None] | None = None,
        sender_lookup: Callable[[UUID], SenderLookup | None] | None = None,
        hosted_context: Callable[[UUID], HostedContext | None] | None = None,
        active_handoff: Callable[[UUID], tuple[int | None, bool]] | None = None,
        opening_notes: Callable[[HarnessTurn], tuple[object, ...]] | None = None,
        draft_for: Callable[[HarnessTurn], VisibleDraft | None] | None = None,
        timeline_changed: Callable[[UUID], None] | None = None,
        admit: Callable[[UUID], Awaitable[bool]] | None = None,
        steering_allowed: Callable[[UUID], bool] | None = None,
        quota_retry: Callable[[UUID], bool] | None = None,
        quiesce_agent: Callable[[UUID], Awaitable[None]] | None = None,
        block_new_claims: Callable[[], bool] | None = None,
        on_turn_finished: Callable[[], None] | None = None,
        agent_lock: Callable[[UUID], asyncio.Lock] | None = None,
        prices: PriceBook | None = None,
        observe_turn: (
            Callable[[UUID, HostTurnRecord, Sequence[HostUsageRow]], None] | None
        ) = None,
    ) -> None:
        self._writes = writes
        self._clock = clock
        self._driver = driver
        self._profiles = profiles
        self._sender_lookup = sender_lookup
        self._hosted_context = hosted_context
        self._active_handoff = active_handoff
        self._opening_notes = opening_notes
        self._draft_for = draft_for
        self._timeline_changed = timeline_changed
        self._admit = admit
        self._steering_policy = steering_allowed
        self._quota_retry = quota_retry
        self._quiesce_agent = quiesce_agent
        self._block_new_claims = block_new_claims
        self._on_turn_finished = on_turn_finished
        self._agent_lock = agent_lock
        self._prices = prices
        self._observe_turn = observe_turn
        self._agents: dict[UUID, _AgentState] = {}

    @property
    def writes(self) -> HostLocalWrites:
        return self._writes

    def now(self) -> datetime:
        return self._clock.now()

    def _state(self, agent: UUID) -> _AgentState:
        state = self._agents.get(agent)
        if state is None:
            state = self._agents[agent] = _AgentState()
        return state

    @property
    def running_count(self) -> int:
        return sum(1 for state in self._agents.values() if state.active is not None)

    def running_inbox(self, agent: UUID) -> int | None:
        state = self._agents.get(agent)
        if state is None or state.active is None:
            return None
        return state.active.turn.members[0].receipt.inbox_id

    def running_inboxes(self, agent: UUID) -> frozenset[int]:
        state = self._agents.get(agent)
        if state is None or state.active is None:
            return frozenset()
        active = state.active
        return frozenset(
            fact.receipt.inbox_id for batch in active.batches for fact in batch.members
        )

    def running_work(self, agent: UUID) -> dict[int, tuple[TimelineItem, ...]]:
        state = self._agents.get(agent)
        if state is None or state.active is None or not state.active.work:
            return {}
        active = state.active
        work = tuple(item for _, item in sorted(active.work, key=lambda entry: entry[0]))
        return {fact.receipt.inbox_id: work for batch in active.batches for fact in batch.members}

    def notify_timeline(self, agent: UUID) -> None:
        if self._timeline_changed is not None:
            self._timeline_changed(agent)

    def _profile(self, agent: UUID, harness: str) -> RecordProfile:
        if self._profiles is not None:
            found = self._profiles(agent, harness)
            if found is not None:
                return found
        return RecordProfile(harness=harness)  # pyright: ignore[reportArgumentType]

    def _deliverable(self, fact: HostInboundFact) -> bool:
        if is_quota_warning(fact):
            return False
        return fact.kind in _DELIVERABLE_KINDS

    def _pending_batch(
        self, pending: Sequence[HostInboundFact], *, steering: bool
    ) -> tuple[HostInboundFact, ...]:
        """The next delivery batch; a composer compact command is always its own input."""
        for index, fact in enumerate(pending):
            if fact.kind != "chat" or not is_compact_composer_command(inbound_content(fact)):
                continue
            if index == 0:
                return () if steering else (fact,)
            return tuple(pending[:index])
        return tuple(pending)

    @staticmethod
    def _restore_pending(state: _AgentState, batches: Sequence[HarnessTurn]) -> None:
        returned = [fact for batch in batches for fact in batch.members]
        if not returned:
            return
        merged = [*returned, *state.pending]
        merged.sort(key=lambda fact: fact.receipt.inbox_id)
        state.pending = merged

    def _take_start(self, state: _AgentState) -> tuple[tuple[HostInboundFact, ...], bool] | None:
        if self._block_new_claims is not None and self._block_new_claims():
            return None
        if state.handoff is not None and state.handoff_wake:
            return (state.handoff,), True
        facts = self._pending_batch(state.pending, steering=False)
        return None if not facts else (facts, False)

    def _drain(self, agent: UUID, state: _AgentState) -> bool:
        """Read new deliverable inbox rows into the pending queue; True when a steer arrived."""
        steer = False
        with self._writes.local_turn_transaction(agent, write=False) as (conn, authority):
            if not authority.writable:
                return False
            while rows := read_inbound_facts(conn, agent, after_id=state.cursor, limit=_PAGE):
                state.cursor = rows[-1].receipt.inbox_id
                for fact in rows:
                    if self._drain_fact(agent, state, conn, fact):
                        steer = True
        return steer

    def _drain_fact(
        self, agent: UUID, state: _AgentState, conn: Connection, fact: HostInboundFact
    ) -> bool:
        if fact.kind == HARNESS_HANDOFF_KIND:
            self._read_handoff_row(agent, state, conn, fact)
            return False
        if not self._deliverable(fact) or self._row_settled(conn, state, fact):
            return False
        state.pending.append(fact)
        return fact.delivery is InboxDelivery.STEER

    def _read_handoff_row(
        self, agent: UUID, state: _AgentState, conn: Connection, fact: HostInboundFact
    ) -> None:
        if self._row_settled(conn, state, fact, pending_check=False):
            return
        handoff_id, wake = (
            (None, False) if self._active_handoff is None else self._active_handoff(agent)
        )
        if handoff_id == fact.receipt.inbox_id:
            state.handoff = fact
            state.handoff_wake = wake

    def _row_settled(
        self,
        conn: Connection,
        state: _AgentState,
        fact: HostInboundFact,
        *,
        pending_check: bool = True,
    ) -> bool:
        inbox_id = fact.receipt.inbox_id
        if read_projected_turn_for_inbox(conn, inbox_id) is not None:
            return True
        if has_turn_schema(conn) and read_turn(conn, inbox_id) is not None:
            return True
        if not pending_check:
            return False
        if any(item.receipt.inbox_id == inbox_id for item in state.pending):
            return True
        return state.active is not None and inbox_id in self._active_ids(state.active)

    def _record_batch(
        self, agent: UUID, key: str, facts: Sequence[HostInboundFact], *, write: bool
    ) -> bool:
        with self._writes.local_turn_transaction(agent, write=write) as (conn, authority):
            if not authority.writable or client_owned_home(conn):
                return False
            record_delivery_batch(
                conn,
                key,
                tuple(fact.receipt.inbox_id for fact in facts),
                created_at=self._clock.now().astimezone(UTC).isoformat(),
            )
            return True

    def _make_turn(
        self,
        agent: UUID,
        facts: Sequence[HostInboundFact],
        key: str,
        *,
        steering: HarnessSteering | None,
        handoff_id: int | None = None,
        handoff_fact: HostInboundFact | None = None,
        previous: PreviousTurn | None = None,
    ) -> HarnessTurn:
        lookup = None if self._sender_lookup is None else self._sender_lookup(agent)
        handoff = handoff_fact
        if handoff is None and handoff_id is not None:
            handoff = next((fact for fact in facts if fact.receipt.inbox_id == handoff_id), None)
        turn = HarnessTurn(
            key=key,
            members=tuple(facts),
            previous=previous,
            sender_lookup=lookup,
            handoff=handoff,
            hosted_context=None if self._hosted_context is None else self._hosted_context(agent),
            steering=steering,
        )
        if self._opening_notes is not None:
            notes = self._opening_notes(turn)
            if notes:
                turn = replace(turn, opening_notes=notes)
        return turn

    def _active_steering(self, agent: UUID, state: _AgentState, active: _Active) -> HarnessSteering:
        return HarnessSteering(
            state.steering_wake,
            lambda: self._reserve_steering(agent, state, active),
            lambda key: self._ack_steering(active, key),
            lambda key: self._reject_steering(state, active, key),
        )

    def _can_steer(self, agent: UUID) -> bool:
        return self._steering_policy is None or self._steering_policy(agent)

    def _reserve_steering(
        self, agent: UUID, state: _AgentState, active: _Active
    ) -> HarnessTurn | None:
        if (
            active is not state.active
            or not state.flush_requested
            or not state.pending
            or not self._can_steer(agent)
        ):
            return None
        root_kind = active.turn.members[0].kind
        if root_kind in (HARNESS_HANDOFF_KIND, QUOTA_RETRY_KIND):
            return None
        facts = self._pending_batch(state.pending, steering=True)
        if not facts:
            return None
        key = combined_input_key([fact.receipt.inbox_id for fact in facts])
        if not self._record_batch(agent, key, facts, write=True):
            return None
        state.flush_requested = False
        state.pending = state.pending[len(facts) :]
        turn = self._make_turn(agent, facts, key, steering=None)
        active.in_flight[key] = turn
        return turn

    def _ack_steering(self, active: _Active, key: str) -> None:
        batch = active.in_flight.pop(key, None)
        if batch is None:
            return
        active.batches.append(batch)
        if key not in active.accepted_keys:
            active.accepted_keys.append(key)

    def _reject_steering(self, state: _AgentState, active: _Active, key: str) -> None:
        batch = active.in_flight.pop(key, None)
        if batch is None:
            return
        self._restore_pending(state, (batch,))

    async def _quiesce(self, agent: UUID) -> None:
        if self._quiesce_agent is not None:
            with suppress(NotCurrentHostError, OSError, RuntimeError):
                await self._quiesce_agent(agent)

    async def _start_active(self, agent: UUID, state: _AgentState) -> _Active | None:
        if not state.pending and not (state.handoff_wake and state.handoff is not None):
            return None
        batch = self._take_start(state)
        if batch is None:
            return None
        facts, from_handoff = batch
        key = combined_input_key([fact.receipt.inbox_id for fact in facts])
        if not self._record_batch(agent, key, facts, write=True):
            return None
        if from_handoff:
            handoff_id, handoff_fact = facts[0].receipt.inbox_id, facts[0]
        else:
            state.pending = state.pending[len(facts) :]
            handoff_fact = state.handoff
            handoff_id = (
                handoff_fact.receipt.inbox_id
                if handoff_fact is not None
                else (None if self._active_handoff is None else self._active_handoff(agent)[0])
            )
        state.handoff = None
        state.handoff_wake = False
        state.flush_requested = False
        state.steering_wake = asyncio.Event()
        active = _Active(
            turn=HarnessTurn(key, facts),
            started_at=self._clock.now(),
        )
        steering = self._active_steering(agent, state, active)
        previous = self._previous_turn(agent)
        turn = self._make_turn(
            agent,
            facts,
            key,
            steering=steering,
            handoff_id=handoff_id,
            handoff_fact=handoff_fact,
            previous=previous,
        )
        active.turn = turn
        active.batches = [turn]
        active.accepted_keys = [key]
        state.active = active
        self.notify_timeline(agent)
        return active

    def _failure_outcome(
        self,
        active: _Active,
        status: HarnessOutcomeStatus,
        detail: str | None,
        quota: HarnessQuotaExhaustedError | None = None,
    ) -> HarnessTurnOutcome:
        return HarnessTurnOutcome(status, self._harness_of(active), detail=detail, quota=quota)

    async def _drive_turn(self, agent: UUID, active: _Active) -> HarnessTurnOutcome:
        try:
            draft = None if self._draft_for is None else self._draft_for(active.turn)
            return await self._driver.run_turn(
                active.turn,
                draft=draft,
                on_work_step=lambda step, ordinal: self._record_work_step(
                    agent, active, step, ordinal
                ),
            )
        except asyncio.CancelledError:
            if not (active.cancel_requested or active.shutdown):
                raise
            return self._failure_outcome(
                active, HarnessOutcomeStatus.INTERRUPTED, "The turn was cancelled"
            )
        except Exception as error:
            return self._error_outcome(agent, active, error)

    def _record_work_step(
        self, agent: UUID, active: _Active, step: TimelineItem, ordinal: int | None
    ) -> None:
        entries = {item.item_id: (position, item) for position, item in active.work}
        existing = entries.get(step.item_id)
        if ordinal is None:
            position = (
                existing[0]
                if existing is not None
                else max((entry[0] for entry in entries.values()), default=-1) + 1
            )
        else:
            position = ordinal
        entries[step.item_id] = (position, step)
        active.work = tuple(sorted(entries.values(), key=lambda entry: entry[0]))
        self.notify_timeline(agent)

    def _activity_record(self, active: _Active, status: HostTurnStatus) -> HostTurnRecord:
        receipt = active.turn.members[0].receipt
        return HostTurnRecord(
            receipt.inbox_id,
            receipt.inbox_operation_id,
            receipt.digest,
            status,
        )

    async def _record_turn_activity(
        self,
        agent: UUID,
        record: HostTurnRecord,
        usage_rows: Sequence[HostUsageRow] = (),
    ) -> None:
        if self._observe_turn is None:
            return
        try:
            await asyncio.to_thread(self._observe_turn, agent, record, usage_rows)
        except Exception:
            logger.opt(exception=True).warning(
                "Could not record delivery activity for agent {}", agent
            )

    def _error_outcome(self, agent: UUID, active: _Active, error: Exception) -> HarnessTurnOutcome:
        if isinstance(error, HarnessQuotaExhaustedError):
            return self._failure_outcome(
                active, HarnessOutcomeStatus.QUOTA_EXHAUSTED, str(error), error
            )
        if isinstance(error, HostTurnNotSubmittedError):
            return self._failure_outcome(
                active, HarnessOutcomeStatus.NOT_SUBMITTED, str(error) or None
            )
        if isinstance(error, HostTurnInterruptedError):
            return self._failure_outcome(
                active, HarnessOutcomeStatus.INTERRUPTED, str(error) or None
            )
        if isinstance(error, HostTurnContractError):
            return self._failure_outcome(active, HarnessOutcomeStatus.FAILED, str(error) or None)
        if isinstance(error, (HostAgyStopWithoutProjectionError, HostTurnOutcomeUnknownError)):
            return self._failure_outcome(active, HarnessOutcomeStatus.UNKNOWN, str(error) or None)
        logger.opt(exception=True).warning("Delivery turn failed for agent {}", agent)
        return self._failure_outcome(
            active, HarnessOutcomeStatus.UNKNOWN, f"{type(error).__name__}: {error}"
        )

    async def _run_active(self, agent: UUID, state: _AgentState, active: _Active) -> None:
        await self._record_turn_activity(
            agent, self._activity_record(active, HostTurnStatus.RUNNING)
        )
        outcome = await self._drive_turn(agent, active)
        self._reconcile_steering(active, outcome)
        active.last_outcome = outcome
        usage_rows: tuple[HostUsageRow, ...] = ()
        try:
            recorded = await asyncio.to_thread(self._record_outcome, agent, active, outcome)
            if recorded is not None:
                usage_rows = recorded
        except Exception:
            logger.opt(exception=True).warning(
                "Could not record the delivery outcome for agent {}", agent
            )
        finally:
            status = (
                HostTurnStatus.COMPLETED
                if outcome.status is HarnessOutcomeStatus.COMPLETED
                else HostTurnStatus.FAILED
            )
            await self._record_turn_activity(
                agent, self._activity_record(active, status), usage_rows
            )
            if state.active is active:
                if active.in_flight:
                    self._restore_pending(state, tuple(active.in_flight.values()))
                    active.in_flight.clear()
                state.active = None
            if self._on_turn_finished is not None:
                self._on_turn_finished()
            self.notify_timeline(agent)
            self._writes.waker.wake(agent)

    @staticmethod
    def _reconcile_steering(active: _Active, outcome: HarnessTurnOutcome) -> None:
        observed = {
            key
            for observation in outcome.observations
            if isinstance(observation, TurnObservation)
            for key in observation.input_keys
        }
        for key in tuple(active.in_flight):
            if key not in observed:
                continue
            batch = active.in_flight.pop(key)
            active.batches.append(batch)
            if key not in active.accepted_keys:
                active.accepted_keys.append(key)

    def _harness_of(self, active: _Active) -> RecordHarness | Literal["meiva"]:
        # A fallback identity when the driver failed before returning one.
        state_harness = getattr(self._driver, "active_harness", None)
        found: object = state_harness(active.turn.agent) if callable(state_harness) else None
        match found:
            case Harness.CLAUDE_CODE:
                return "claude_code"
            case Harness.MEIVA:
                return "meiva"
            case Harness.CODEX:
                return "codex"
            case Harness.ANTIGRAVITY:
                return "antigravity"
            case _:
                return "claude_code"

    def _record_outcome(
        self, agent: UUID, active: _Active, outcome: HarnessTurnOutcome
    ) -> tuple[HostUsageRow, ...] | None:
        now = self._clock.now()
        try:
            return self._write_outcome(agent, active, outcome, now)
        except Exception as error:
            logger.opt(exception=True).warning(
                "Could not record the delivery outcome for agent {}", agent
            )
            self._record_failure_gap(agent, active, outcome, error, now)
            return None

    def _write_outcome(
        self,
        agent: UUID,
        active: _Active,
        outcome: HarnessTurnOutcome,
        now: datetime,
    ) -> tuple[HostUsageRow, ...] | None:
        observations = normalize_observations(
            outcome,
            turn_key=active.turn.key,
            accepted_keys=active.accepted_keys,
            started_at=active.started_at,
            now=now,
        )
        with self._writes.local_turn_transaction(agent, write=False) as (conn, _):
            plans, gaps = build_projection_plans(
                conn,
                agent,
                observations,
                outcome=outcome,
                profile_for=self._profile,
                meiva_evidence=meiva_evidence,
                now=now,
                prices=self._prices,
            )
        validated_gaps: list[ProjectionGap] = []
        for gap in outcome.projection_gaps:
            if not isinstance(gap, ProjectionGap):
                raise TypeError("A driver projection gap must be a ProjectionGap")
            validated_gaps.append(gap)
        gaps = [*validated_gaps, *gaps]
        usage_rows: list[HostUsageRow] = []
        with self._writes.local_turn_transaction(agent, write=True) as (conn, authority):
            if not authority.writable:
                return None
            require_managed(conn)
            for (
                observation,
                profile,
                work,
                has_reply,
                reply_mode,
                usage,
                invalid_visibility,
                last_inbox_id,
            ) in plans:
                enriched = with_times(observation, active.started_at, now)
                usage_rows.extend(usage)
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
                self._stage_reply_correction(
                    conn, agent, invalid_visibility=invalid_visibility, last_inbox_id=last_inbox_id
                )
            for gap in gaps:
                record_projection_gap(conn, gap)
            self._stage_settlement(conn, agent, active, outcome)
            self._writes.waker.wake(agent)
        return tuple(usage_rows)

    def _stage_reply_correction(
        self,
        conn: Connection,
        agent: UUID,
        *,
        invalid_visibility: bool,
        last_inbox_id: int | None,
    ) -> None:
        if not invalid_visibility or last_inbox_id is None:
            return
        inbound = read_inbound_fact(conn, agent, last_inbox_id)
        if inbound is not None:
            stage_delivery_reply_correction(conn, self._writes, agent, inbound)

    def _stage_settlement(
        self, conn: Connection, agent: UUID, active: _Active, outcome: HarnessTurnOutcome
    ) -> None:
        if (
            outcome.quota is not None
            and outcome.quota.replayable
            and (self._quota_retry is not None and self._quota_retry(agent))
        ):
            for batch in active.batches:
                stage_quota_retry(conn, agent, batch.members)
        if active.shutdown or outcome.status in (
            HarnessOutcomeStatus.INTERRUPTED,
            HarnessOutcomeStatus.FAILED,
            HarnessOutcomeStatus.UNKNOWN,
        ):
            record_stop_note(
                conn,
                agent,
                active.turn.inbound,
                shutdown=active.shutdown,
                outcome_status=outcome.status,
                lost=self._driver.stopped_work(agent),
            )

    def _record_failure_gap(
        self,
        agent: UUID,
        active: _Active,
        outcome: HarnessTurnOutcome,
        error: Exception,
        now: datetime,
    ) -> None:
        detail = f"{type(error).__name__}: {error}" if str(error) else type(error).__name__
        gap = projection_gap(
            outcome.harness,
            outcome.session_id,
            f"delivery:{active.turn.key}",
            detail,
            now,
        )
        try:
            with self._writes.local_turn_transaction(agent, write=True) as (conn, authority):
                if not authority.writable:
                    return
                record_projection_gap(conn, gap)
        except Exception:
            logger.opt(exception=True).warning(
                "Could not record the delivery projection gap for agent {}", agent
            )

    async def _start_idle(self, agent: UUID, state: _AgentState) -> bool:
        lock = None if self._agent_lock is None else self._agent_lock(agent)
        if lock is not None:
            await lock.acquire()
        try:
            await self._quiesce(agent)
            if self._admit is not None and not await self._admit(agent):
                return False
            _ = self._drain(agent, state)
            if not state.pending and not (state.handoff_wake and state.handoff is not None):
                return False
            try:
                return await self._start_active(agent, state) is not None
            except (NotCurrentHostError, OSError, RuntimeError):
                return False
        finally:
            if lock is not None:
                lock.release()

    async def _serve_active(
        self,
        agent: UUID,
        state: _AgentState,
        wake: asyncio.Event,
        stop: asyncio.Event,
    ) -> None:
        active = state.active
        if active is None:
            return
        async with asyncio.TaskGroup() as tasks:
            active.task = tasks.create_task(self._run_active(agent, state, active))
            while not stop.is_set() and state.active is active:
                if self._drain(agent, state):
                    state.flush_requested = True
                if state.flush_requested and state.pending and self._can_steer(agent):
                    state.steering_wake.set()
                async with asyncio.TaskGroup() as waiters:
                    waiter = waiters.create_task(wake.wait())
                    _ = await asyncio.wait(
                        {waiter, active.task}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if not active.task.done():
                        waiter.cancel()

    async def run_inbox(self, agent: UUID, wake: asyncio.Event, stop: asyncio.Event) -> None:
        state = self._state(agent)
        while not stop.is_set():
            _ = await wake.wait()
            wake.clear()
            while not stop.is_set():
                if state.active is None and not await self._start_idle(agent, state):
                    break
                if state.active is not None:
                    await self._serve_active(agent, state, wake, stop)

    def interrupt(self, agent: UUID) -> bool:
        state = self._agents.get(agent)
        if state is not None and state.active is not None:
            state.active.cancel_requested = True
        return self._driver.interrupt(agent)

    def stopped_work(self, agent: UUID) -> tuple[str, ...]:
        return self._driver.stopped_work(agent)

    def schedule_work(self, agent: UUID) -> tuple[BackgroundItem, ...]:
        return self._driver.schedule_work(agent)

    def _active_ids(self, active: _Active) -> set[int]:
        return {
            fact.receipt.inbox_id
            for batch in (*active.batches, *active.in_flight.values())
            for fact in batch.members
        }

    def interrupt_with_reason(
        self,
        request: InboundRequest,
        *,
        selected: int | None,
        authorize: HostScopeCheck,
    ) -> tuple[bool, HostTurnRecord | None]:
        stopped: HostTurnRecord | None = None
        result = False
        with self._writes.local_turn_transaction(
            request.agent, write=True, authorize=authorize
        ) as (
            conn,
            _,
        ):
            require_managed(conn)
            accepted = self._writes.stage_inbound(conn, request, target=request.agent)
            inbox_id = accepted.receipt.inbox_id
            state = self._agents.get(request.agent)
            active = None if state is None else state.active
            if accepted.inserted:
                stopped_id = None
                if (
                    active is not None
                    and selected is not None
                    and selected in self._active_ids(active)
                ):
                    root = active.turn.members[0]
                    stopped_id = root.receipt.inbox_id
                    result = True
                    active.cancel_requested = True
                    stopped = HostTurnRecord(
                        root.receipt.inbox_id,
                        root.receipt.inbox_operation_id,
                        root.receipt.digest,
                        HostTurnStatus.RUNNING,
                        cancel_requested=True,
                    )
                record_delivery_interrupt(conn, inbox_id, stopped_id)
            else:
                found, stopped_id = read_delivery_interrupt(conn, inbox_id)
                if found:
                    result = stopped_id is not None
                    if stopped_id is not None:
                        stopped = HostTurnRecord(
                            stopped_id,
                            "unknown",
                            "0" * 64,
                            HostTurnStatus.RUNNING,
                            cancel_requested=True,
                        )
        if accepted.inserted:
            self.notify_timeline(request.agent)
        self._writes.waker.wake(request.agent)
        return result, stopped

    def request_cancel(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> HostTurnRecord:
        with self._writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            authority,
        ):
            if not authority.writable:
                raise NotCurrentHostError(f"agent {agent} is not active on this host; re-route")
            require_managed(conn)
        state = self._agents.get(agent)
        if state is None or state.active is None:
            raise HostTurnNotFoundError("host turn has no matching claim")
        active = state.active
        member_ids = {
            fact.receipt.inbox_id for batch in active.batches for fact in batch.members
        } | {fact.receipt.inbox_id for batch in active.in_flight.values() for fact in batch.members}
        if inbox_id not in member_ids:
            raise HostTurnNotFoundError("host turn has no matching claim")
        fact = active.turn.members[0]
        active.cancel_requested = True
        if not self._driver.interrupt(agent) and active.task is not None:
            _ = active.task.cancel()
        return HostTurnRecord(
            inbox_id=inbox_id,
            inbox_operation_id=fact.receipt.inbox_operation_id,
            receipt_digest=fact.receipt.digest,
            status=HostTurnStatus.RUNNING,
            cancel_requested=True,
        )

    def signal_cancel(self, agent: UUID, record: HostTurnRecord) -> None:
        try:
            _ = self.request_cancel(agent, record.inbox_id)
        except HostTurnNotFoundError:
            return

    def cancel_for_shutdown(self) -> None:
        for state in self._agents.values():
            active = state.active
            if active is None:
                continue
            active.shutdown = True
            active.cancel_requested = True
            if active.task is not None:
                _ = active.task.cancel()

    async def quiesce(self, agent: UUID) -> None:
        await self._quiesce(agent)

    async def read_reply(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> str | None:
        return await asyncio.to_thread(
            read_reply,
            self._writes,
            agent,
            inbox_id,
            authorize=authorize,
            profiles=self._profiles,
            now=self._clock.now(),
            prices=self._prices,
        )

    async def read_latest_reply(
        self, agent: UUID, *, authorize: HostScopeCheck | None = None
    ) -> str | None:
        return await read_latest_reply(
            self._writes,
            agent,
            authorize=authorize,
            profiles=self._profiles,
            now=self._clock.now(),
            prices=self._prices,
        )

    def _previous_turn(self, agent: UUID) -> PreviousTurn | None:
        return previous_turn(
            self._writes,
            agent,
            profiles=self._profiles,
            now=self._clock.now(),
            prices=self._prices,
        )
