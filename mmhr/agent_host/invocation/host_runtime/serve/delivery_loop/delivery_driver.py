"""Bind the delivery lane to configured sessions and their durable record readers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from uuid import UUID

from base.api_contracts.harness.arp.events import ArpEvent, TurnCompleted, TurnFaulted
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock import Clock
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.session.failure import HarnessStartError
from mmhr.agent_host.invocation.external.harness_adapter import HarnessAdapterPort
from mmhr.agent_host.invocation.external.harness_process import HarnessProcessRecord
from mmhr.agent_host.invocation.host_local import HarnessTurn, HostLocalWrites, inbound_received_at
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    RecordScan,
    TurnObservation,
    observe_faulted_turn,
    projection_gap,
)
from mmhr.agent_host.invocation.provider.records.record_analysis import (
    AnalysisLoader,
    RecordAnalysisBatch,
)
from mmhr.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    TurnEvidencePlan,
)
from mmhr.agent_host.invocation.settlement.delivery_store import (
    delivery_keys_after,
    read_delivery_batches,
    resolve_members,
)
from mmhr.agent_host.invocation.settlement.model_calls import book_reported_calls
from mmhr.agent_host.invocation.settlement.open_turn import (
    StopCause,
    TurnStop,
    projected_harness,
    read_open_turn,
    stop_open_turn,
)
from mmhr.agent_host.invocation.settlement.projection_store import read_projected_turn_for_inbox
from mmhr.agent_host.invocation.settlement.settled_input import (
    is_settled,
    note_undecided_inputs,
    settle_uncertain_inputs,
)
from mmhr.agent_host.invocation.settlement.stop_note import (
    MAX_STOP_NOTES_IN_A_ROW,
    settle_stop,
)

from .delivery_session import RecordDrain, Terminal
from .startup import ObservationCommit, catch_up_timeline, record_observations, startup_keys

_TAIL_VISIBILITY_WAIT = (0.05, 0.15, 0.35)
# Every lane starts at once. Settling reads records in a subprocess or a parser, so a Host that
# crashed with many turns open would otherwise take every worker thread the web routes also need.
_SETTLING_AT_ONCE = 4


@dataclass(slots=True)
class HostDrivers:
    writes: HostLocalWrites
    clock: Clock
    active_harness: Callable[[UUID], Harness | None]
    active_handoff: Callable[[UUID], tuple[int | None, bool]]
    adapters: Mapping[Harness, HarnessAdapterPort]
    read_record: AnalysisLoader
    began: datetime = field(init=False)
    _verified: set[tuple[UUID, Harness]] = field(default_factory=set)
    processes: HarnessProcessRecord = field(init=False)
    # Lanes that wait for a harness to end can hold every shared worker thread, and only the kill
    # ends their wait. So it has threads of its own, which start when they are needed.
    _killers: ThreadPoolExecutor = field(
        default_factory=partial(ThreadPoolExecutor, thread_name_prefix="harness-kill")
    )
    _settling: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(_SETTLING_AT_ONCE)
    )
    # Nothing waits for a timeline to catch up, so it never takes more than one worker thread.
    _catching_up: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1))

    def __post_init__(self) -> None:
        self.processes = HarnessProcessRecord(self.writes)
        self.began = self.clock.now()

    def _active_adapter(self, agent: UUID) -> HarnessAdapterPort | None:
        harness = self.active_harness(agent)
        return None if harness is None else self.adapters[harness]

    def _session_adapter(self, session: HarnessSession) -> HarnessAdapterPort:
        return self.adapters[Harness(session.harness)]

    def _profile(self, agent: UUID, harness: str) -> RecordProfile | None:
        name = Harness(harness)
        return self.adapters[name].record_profile(agent, name)

    async def ready(self, agent: UUID) -> bool:
        adapter = self._active_adapter(agent)
        return adapter is not None and await adapter.ready(agent)

    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        """Open a session once no earlier harness process can write to it."""
        await asyncio.to_thread(self.processes.reap, agent)
        harness = self.active_harness(agent)
        if harness is None:
            raise RuntimeError(f"No harness is configured for {agent}")
        adapter = self.adapters[harness]
        if (agent, harness) not in self._verified:
            await adapter.verify_record(agent)
            self._verified.add((agent, harness))
        session = await adapter.open_session(agent, first)
        try:
            if (pid := adapter.cli_pid(session)) is not None:
                await asyncio.to_thread(self.processes.install, agent, pid)
        except BaseException as error:
            try:
                await adapter.close_session(session, reason="session startup failed")
            finally:
                adapter.forget_session(session)
            if isinstance(error, Exception):
                raise HarnessStartError(session.harness, None) from error
            raise
        return session

    async def broken_by_update(self, session: HarnessSession) -> bool:
        return await self._session_adapter(session).broken_by_update(session)

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, batch: HarnessTurn
    ) -> HarnessInput:
        return await self._session_adapter(session).prepare_input(agent, session, batch)

    def session_identity(self, session: HarnessSession) -> str:
        return self._session_adapter(session).session_identity(session)

    def withdraw_input(self, session: HarnessSession, key: str) -> None:
        self._session_adapter(session).withdraw_input(session, key)

    async def observe_event(self, agent: UUID, session: HarnessSession, event: ArpEvent) -> bool:
        return await self._session_adapter(session).observe_event(agent, session, event)

    async def close_session(self, agent: UUID, session: HarnessSession, *, reason: str) -> None:
        try:
            await self._session_adapter(session).close_session(session, reason=reason)
        finally:
            await asyncio.to_thread(self.processes.reap, agent)

    async def shutdown_session(self, session: HarnessSession, *, turn_id: str) -> bool:
        return await self._session_adapter(session).shutdown_session(session, turn_id=turn_id)

    async def kill_harness(self, agent: UUID) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._killers, self.processes.kill, agent)

    def _consumed(self, agent: UUID, members: frozenset[int]) -> frozenset[int]:
        if not members:
            return frozenset()
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            return frozenset(inbox_id for inbox_id in members if is_settled(conn, inbox_id))

    async def _commit(
        self, agent: UUID, scan: RecordScan, analyses: RecordAnalysisBatch | None = None
    ) -> ObservationCommit:
        await book_reported_calls(self.writes, agent, scan.calls)
        return await record_observations(
            self.writes,
            self.clock,
            self._profile,
            agent,
            scan.turns,
            scan.gaps,
            analyses=analyses,
        )

    async def catch_up(self, agent: UUID, publishing: Callable[[], bool]) -> bool:
        async with self._catching_up:
            analyses = RecordAnalysisBatch(self.read_record)
            evidence_of = partial(self._evidence_of, agent, analyses)
            return await catch_up_timeline(
                self.writes,
                self.clock,
                agent,
                evidence_of,
                publishing,
                self.began,
            )

    def _evidence_of(
        self,
        agent: UUID,
        analyses: RecordAnalysisBatch,
        turn: ProjectedTurn,
        input_keys: Callable[[], tuple[str, ...]],
    ) -> TurnEvidencePlan:
        """Read the record of the harness that ran `turn`, which need not be the current one."""
        adapter = self.adapters[Harness(turn.result.harness)]
        return adapter.evidence_plan(agent, turn, analyses, input_keys)

    async def project(
        self,
        agent: UUID,
        session: HarnessSession,
        *,
        writer_alive: bool,
        terminal: Terminal | None,
        submitted: tuple[HarnessTurn, ...],
    ) -> RecordDrain:
        unread = await self._project_record(
            agent, session, writer_alive=writer_alive, terminal=terminal
        )
        members = frozenset(fact.receipt.inbox_id for batch in submitted for fact in batch.members)
        consumed = await asyncio.to_thread(self._consumed, agent, members)
        uncertain, undecided = await asyncio.to_thread(
            self._left_open, agent, unread, members - consumed, writer_alive=writer_alive
        )
        if not writer_alive:
            self._session_adapter(session).forget_session(session)
        return RecordDrain(consumed, uncertain, undecided)

    async def _project_record(
        self, agent: UUID, session: HarnessSession, *, writer_alive: bool, terminal: Terminal | None
    ) -> RecordScan:
        """Project the record; what it leaves open comes back as `gaps` and `unfinished`."""
        session_id, scan, projected = await self._scan_and_commit(
            agent, session, writer_alive=writer_alive, terminal=terminal
        )
        if terminal is not None:
            await self._record_fault(agent, session, session_id, terminal)
        if terminal is None or not _expects_record(terminal):
            return replace(scan, gaps=projected.gaps)
        native = (
            None
            if terminal.started is None
            else self._session_adapter(session).record_turn_id(terminal.started)
        )
        for delay in _TAIL_VISIBILITY_WAIT:
            if _matching_terminal(terminal, native, scan, projected):
                return replace(scan, gaps=projected.gaps)
            await self.clock.asleep(delay)
            session_id, scan, projected = await self._scan_and_commit(
                agent, session, writer_alive=writer_alive, terminal=terminal
            )
        if _matching_terminal(terminal, native, scan, projected):
            return replace(scan, gaps=projected.gaps)
        gap = projection_gap(
            projected_harness(session.harness),
            session_id,
            f"turn:{terminal.event.turn_id}",
            "Terminal event has no verified closed record",
            self.clock.now(),
            input_keys=tuple(sorted(terminal.keys)),
        )
        _ = await self._commit(agent, RecordScan(gaps=(gap,)))
        return replace(scan, gaps=(*projected.gaps, gap))

    async def _record_fault(
        self, agent: UUID, session: HarnessSession, session_id: str | None, terminal: Terminal
    ) -> None:
        event = terminal.event
        if isinstance(event, TurnFaulted) and not terminal.cancelled and terminal.keys:
            keys = tuple(sorted(terminal.keys))
            await self._record_failure(agent, session, session_id, event.turn_id, keys, event.error)

    async def record_unread(
        self, agent: UUID, session: HarnessSession, keys: tuple[str, ...]
    ) -> None:
        """Fail the inputs that no session read in all their tries."""
        if not keys:
            return
        text = (
            f"The Agent's harness ({session.harness}) stopped {MAX_STOP_NOTES_IN_A_ROW + 1} times "
            "in a row before it read this message, so it was not started again. Send a "
            "message to try again."
        )
        await self._record_failure(agent, session, None, keys[0], keys, text)

    async def _record_failure(
        self,
        agent: UUID,
        session: HarnessSession,
        session_id: str | None,
        turn_id: str,
        keys: tuple[str, ...],
        text: str,
    ) -> None:
        """Record a failed turn that its harness record does not hold, so that its inputs are not
        offered again and the user reads why it failed."""
        observation = observe_faulted_turn(
            projected_harness(session.harness),
            session_id or "unopened",
            turn_id,
            keys,
            text,
            self.clock.now(),
        )
        if await asyncio.to_thread(self._lacks_record, agent, observation):
            _ = await self._commit(agent, RecordScan((observation,)))

    def _lacks_record(self, agent: UUID, observation: TurnObservation) -> bool:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            turn = read_open_turn(conn)
            # A stop cut this turn short; its note explains it.
            stopped = turn is not None and turn.stop is not None
            members = resolve_members(conn, observation)
            return (
                bool(members)
                and not stopped
                and all(read_projected_turn_for_inbox(conn, item) is None for item in members)
            )

    async def _scan_and_commit(
        self, agent: UUID, session: HarnessSession, *, writer_alive: bool, terminal: Terminal | None
    ) -> tuple[str | None, RecordScan, ObservationCommit]:
        adapter = self._session_adapter(session)
        analyses = RecordAnalysisBatch(self.read_record)
        scan = await adapter.scan_record(
            agent,
            session,
            writer_alive=writer_alive,
            event=None if terminal is None else terminal.event,
            started=None if terminal is None else terminal.started,
            analyses=analyses,
        )
        return adapter.session_identity(session), scan, await self._commit(agent, scan, analyses)

    async def _startup_scan(
        self, agent: UUID, keys: tuple[str, ...], analyses: RecordAnalysisBatch
    ) -> RecordScan:
        adapter = self._active_adapter(agent)
        if adapter is None:
            return RecordScan()
        scan = await asyncio.to_thread(adapter.startup_scan, agent, keys, analyses)
        handoff, _ = self.active_handoff(agent)
        if handoff is None or not scan.verified_absent:
            return scan
        # A handoff is stored after the old writer closes. The new harness cannot establish
        # absence for a batch the old one could have taken.
        offered = await asyncio.to_thread(self._offered_after_handoff, agent, handoff)
        return replace(scan, verified_absent=scan.verified_absent & offered)

    def _offered_after_handoff(self, agent: UUID, handoff: int) -> frozenset[str]:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            received = inbound_received_at(conn, handoff)
            return frozenset() if received is None else delivery_keys_after(conn, received)

    async def startup(self, agent: UUID) -> frozenset[int]:
        """Settle what the previous Host left; only an Agent with an unsettled turn needs its
        record read for that."""
        async with self._settling:
            return await self._startup(agent)

    async def _startup(self, agent: UUID) -> frozenset[int]:
        keys = await asyncio.to_thread(startup_keys, self.writes, agent)
        if keys is None:
            return frozenset()
        # A survivor leaves the lane unsettled. Only a successful reap licenses a cold read,
        # including the scan of inputless usage records.
        await asyncio.to_thread(self.processes.reap, agent)
        undecided: frozenset[int] = frozenset()
        if await asyncio.to_thread(self._unsettled, agent):
            analyses = RecordAnalysisBatch(self.read_record)
            scan = await self._startup_scan(agent, keys, analyses)
            undecided = await self.recover(agent, scan, analyses)
        adapter = self._active_adapter(agent)
        if adapter is not None:
            await adapter.book_calls(agent)
        return undecided

    async def decide(self, agent: UUID, undecided: frozenset[int]) -> RecordDrain:
        """Read the record again for inputs that it could not decide about. No session is open."""
        async with self._settling:
            keys = await asyncio.to_thread(startup_keys, self.writes, agent)
            if keys is None:
                return RecordDrain(frozenset(), undecided=undecided)
            await asyncio.to_thread(self.processes.reap, agent)
            analyses = RecordAnalysisBatch(self.read_record)
            scan = await self._startup_scan(agent, keys, analyses)
            committed = await self._commit(agent, scan, analyses)
            unread = replace(scan, gaps=committed.gaps)
            left = await asyncio.to_thread(
                self._settle, agent, None, unread, undecided, noted=undecided
            )
            consumed = await asyncio.to_thread(self._consumed, agent, undecided)
            return RecordDrain(consumed, undecided=left - consumed)

    def _unsettled(self, agent: UUID) -> bool:
        """Whether a turn is still open, or an offered input is not settled."""
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            if read_open_turn(conn) is not None:
                return True
        return bool(self._unsettled_batches(agent))

    async def recover(
        self, agent: UUID, scan: RecordScan, analyses: RecordAnalysisBatch | None = None
    ) -> frozenset[int]:
        """Settle what the previous Host left, from the record it left; the inputs that wait
        because that record cannot be read."""
        # Before the commit: projecting the record closes the turn an unclean stop left open.
        stop = await asyncio.to_thread(self._mark_crashed, agent)
        held = frozenset(await asyncio.to_thread(self._unsettled_batches, agent))
        committed = await self._commit(agent, scan, analyses)
        unread = replace(scan, gaps=committed.gaps)
        offered = frozenset(await asyncio.to_thread(self._unsettled_batches, agent))
        return await asyncio.to_thread(self._settle, agent, stop, unread, offered, held=held)

    def _mark_crashed(self, agent: UUID) -> TurnStop | None:
        """The stop of the turn the previous Host left open, when it did not settle it."""
        with self.writes.local_turn_transaction(agent, write=True) as (conn, _):
            turn = read_open_turn(conn)
            if turn is None:
                return None
            at = turn.active_at or turn.started_at or self.clock.now().isoformat()
            stop = turn.stop or TurnStop(StopCause.CRASH, at)
            stop_open_turn(conn, stop)
            return stop

    def _settle(
        self,
        agent: UUID,
        stop: TurnStop | None,
        unread: RecordScan,
        offered: frozenset[int],
        *,
        held: frozenset[int] = frozenset(),
        noted: frozenset[int] = frozenset(),
    ) -> frozenset[int]:
        """Settle what `unread` leaves open of `offered`, on the timeline too; the inputs that
        wait. The timeline names the `noted` ones already."""
        uncertain, undecided = self._left_open(agent, unread, offered)
        now = self.clock.now()
        with self.writes.local_turn_transaction(agent, write=True) as (conn, _):
            told = (
                ()
                if stop is None
                else settle_stop(
                    conn, agent, stop, uncertain=uncertain, undecided=undecided, held=held
                )
            )
            settle_uncertain_inputs(conn, agent, uncertain, now, told=told)
            note_undecided_inputs(conn, agent, undecided - noted, now)
        return undecided

    def _left_open(
        self,
        agent: UUID,
        unread: RecordScan,
        offered: frozenset[int],
        *,
        writer_alive: bool = False,
    ) -> tuple[frozenset[int], frozenset[int]]:
        """Return inputs with an unfinished outcome and inputs that still need evidence."""
        if not offered:
            return frozenset(), frozenset()
        keys = set(unread.unfinished)
        whole = False
        for gap in unread.gaps:
            if gap.input_keys is None:
                whole = True
            else:
                keys.update(gap.input_keys)
        if writer_alive and not (keys or whole):
            return frozenset(), frozenset()
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            batches = read_delivery_batches(conn)
        uncertain = offered.intersection(item for key in keys for item in batches.get(key, ()))
        if whole:
            return uncertain, offered - uncertain
        if writer_alive:
            return uncertain, frozenset()
        # An inbox row can belong to more than one offer. Every unresolved offer needs a
        # negative answer before another session can take the row.
        unverified = offered.intersection(
            item for key in batches.keys() - unread.verified_absent for item in batches[key]
        )
        return uncertain, unverified - uncertain

    def _unsettled_batches(self, agent: UUID) -> tuple[int, ...]:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            return tuple(
                inbox_id
                for batch in read_delivery_batches(conn).values()
                for inbox_id in batch
                if not is_settled(conn, inbox_id)
            )


def _expects_record(terminal: Terminal) -> bool:
    event = terminal.event
    return isinstance(event, TurnCompleted) and (not event.is_error or terminal.started is not None)


def _matching_terminal(
    terminal: Terminal, provider_turn_id: str | None, scan: RecordScan, committed: ObservationCommit
) -> bool:
    if provider_turn_id is not None:
        return any(turn.result.provider_turn_id == provider_turn_id for turn in scan.turns)
    if terminal.keys:
        return any(terminal.keys.intersection(turn.input_keys) for turn in scan.turns)
    return bool(committed.turns) or _closed_since(scan, terminal.began)


def _closed_since(scan: RecordScan, began: datetime | None) -> bool:
    """Whether the record closed a turn after `began`: the reading a compaction asks for can
    commit the turn before its end is reported."""
    return began is not None and any(
        turn.ended_at is not None and datetime.fromisoformat(turn.ended_at) >= began
        for turn in scan.turns
    )
