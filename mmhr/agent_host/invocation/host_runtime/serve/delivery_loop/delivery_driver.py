"""Bind the delivery lane to configured sessions and their durable record readers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from sqlite3 import Error as SQLiteError
from subprocess import SubprocessError
from uuid import UUID

from base.api_contracts.harness.arp.events import (
    ArpEvent,
    ContextUsage,
    ModelCallFinished,
    SessionFailed,
    StreamEndReason,
    TurnCompleted,
    TurnFaulted,
    TurnOrigin,
)
from base.api_contracts.runtime.agent.agent_contract import Harness, is_built_in
from base.api_contracts.runtime.agent.runtime_locators import RecordHarness
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.faults import session_recycle_reason
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.session.failure import HarnessConfigurationError, HarnessStartError
from base.log import logger
from mmhr.agent_host.invocation.external.harness_process import HarnessProcessRecord
from mmhr.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    read_discovery_key_scope,
    startup_external_scan,
    verify_external_turn,
)
from mmhr.agent_host.invocation.external.meiva_harness import MeivaHarnessSessions
from mmhr.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from mmhr.agent_host.invocation.external.meiva_harness_session import (
    MeivaHarnessSession,
)
from mmhr.agent_host.invocation.host_local import HarnessTurn, HostLocalWrites
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedHarness,
    ProjectedTurn,
    ProjectedTurnStatus,
    RecordScan,
    TurnObservation,
    observe_faulted_turn,
    observe_meiva_turn,
    projection_gap,
)
from mmhr.agent_host.invocation.provider.records.record_analysis import (
    RecordAnalysisBatch,
    RecordReadings,
)
from mmhr.agent_host.invocation.provider.records.recorded_calls import RecordHome
from mmhr.agent_host.invocation.provider.session_config import HostHarnessConfig
from mmhr.agent_host.invocation.settlement.delivery_projection import (
    TurnEvidencePlan,
    external_evidence,
)
from mmhr.agent_host.invocation.settlement.delivery_store import (
    read_delivery_batches,
    resolve_members,
)
from mmhr.agent_host.invocation.settlement.model_calls import (
    RecordedCallBooks,
    book_model_calls,
    book_reported_calls,
)
from mmhr.agent_host.invocation.settlement.open_turn import (
    StopCause,
    TurnStop,
    read_open_turn,
    stop_open_turn,
)
from mmhr.agent_host.invocation.settlement.projection_store import (
    latest_projected_turn,
    read_projected_sessions,
    read_projected_turn_for_inbox,
    record_input_keys,
)
from mmhr.agent_host.invocation.settlement.settled_input import (
    is_settled,
    note_undecided_inputs,
    settle_uncertain_inputs,
)
from mmhr.agent_host.invocation.settlement.stop_note import (
    MAX_STOP_NOTES_IN_A_ROW,
    settle_stop,
)
from mmhr.domain.birth.harness_cli_login import cli_login

from ...interactions.runtime_overrides import RuntimeHarnesses
from .delivery_session import RecordDrain, Terminal
from .startup import (
    ObservationCommit,
    ProfileFor,
    catch_up_timeline,
    meiva_evidence,
    record_observations,
    startup_keys,
)

_TAIL_VISIBILITY_WAIT = (0.05, 0.15, 0.35)
# Every lane starts at once. Settling reads records in a subprocess or a parser, so a Host that
# crashed with many turns open would otherwise take every worker thread the web routes also need.
_SETTLING_AT_ONCE = 4


@dataclass(slots=True)
class HostDrivers:
    writes: HostLocalWrites
    harness: RuntimeHarnesses
    meiva: MeivaHarnessSessions
    recorded_calls: RecordedCallBooks
    profile_for: ProfileFor
    readings: RecordReadings = field(default_factory=RecordReadings)
    auth_halts: dict[UUID, Harness] = field(default_factory=dict)
    # meiva:note
    # The configuration a session refused, per Agent. Admission stays closed while the Agent still
    # has that configuration; changing it reopens admission.
    # meiva:link mmhr/docs/agents/harness/availability.md
    config_halts: dict[UUID, MeivaHarnessConfig | HostHarnessConfig] = field(default_factory=dict)
    # When this Host process began.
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
        self.began = self.harness.clock.now()

    async def ready(self, agent: UUID) -> bool:
        active = self.harness.active_harness(agent)
        if is_built_in(active):
            config = self.meiva.config(agent)
            return config is not None and self.config_halts.get(agent) != config
        refused = self.config_halts.get(agent)
        if refused is not None and refused == self.harness.settings.get(agent):
            return False
        halted = self.auth_halts.get(agent)
        if halted is None:
            return True
        if active != halted:
            del self.auth_halts[agent]
            return True
        profile = self.harness.settings[agent]
        login = await asyncio.to_thread(
            cli_login,
            halted,
            str(profile.executable),
            environment=profile.environ,
            now=self.harness.clock.now(),
        )
        if login.signed_in is True:
            _ = self.auth_halts.pop(agent, None)
            return True
        return False

    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        """Open a session once no earlier harness process can write to it."""
        await asyncio.to_thread(self.processes.reap, agent)
        session = await self._recall_and_open(agent, first)
        try:
            if (pid := self._cli_pid(session)) is not None:
                await asyncio.to_thread(self.processes.install, agent, pid)
        except BaseException as error:
            await self._close(session, reason="session startup failed")
            if session.harness != "meiva":
                self.harness.sessions.pop(session).forget_session(session)
            if isinstance(error, Exception):
                raise HarnessStartError(session.harness, None) from error
            raise
        return session

    def _cli_pid(self, session: HarnessSession) -> int | None:
        if isinstance(session, MeivaHarnessSession):
            return session.cli_pid
        adapter = self.harness.sessions.get(session)
        return None if adapter is None else adapter.cli_pid(session)

    async def broken_by_update(self, session: HarnessSession) -> bool:
        adapter = self.harness.sessions.get(session)
        return adapter is not None and await adapter.broken_by_update(session)

    async def _recall_and_open(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        built_in = is_built_in(self.harness.active_harness(agent))
        profile = self.meiva.config(agent) if built_in else self.harness.settings[agent]
        if first is None or profile is None:
            return await self._open(agent, first)
        with self.harness.initial.input_context.recalling(first, profile):
            return await self._open(agent, first)

    async def _open(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        if is_built_in(self.harness.active_harness(agent)):
            return await self.meiva.open_session(agent)
        profile = self.harness.settings[agent]
        try:
            await self._verify_record(agent, profile.harness)
            return await self.harness.open_session(agent, first)
        except HarnessConfigurationError:
            self.config_halts[agent] = profile
            raise

    async def _verify_record(self, agent: UUID, harness: Harness) -> None:
        """Refuse to resume a session whose record lost the last completed turn.

        Once per Host and harness: after that, this Host wrote what the record holds. It reads the
        whole record, so it waits for the first session instead of running for every Agent at boot.
        """
        if (agent, harness) in self._verified:
            return
        source = self._current_source(agent)
        turn, keys = await asyncio.to_thread(self._last_completed, agent, harness)
        if source is not None and turn is not None:
            try:
                await asyncio.to_thread(
                    verify_external_turn,
                    source,
                    keys,
                    session_id=turn.result.session_id,
                    turn_key=turn.turn_key,
                    now=self.harness.clock.now(),
                    analyses=RecordAnalysisBatch(self.readings.load),
                )
            except (OSError, RuntimeError, ValueError) as error:
                raise HarnessConfigurationError(str(error)) from error
        self._verified.add((agent, harness))

    def _last_completed(
        self, agent: UUID, harness: Harness
    ) -> tuple[ProjectedTurn | None, tuple[str, ...]]:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            turn = latest_projected_turn(
                conn, harness=harness.value, status=ProjectedTurnStatus.COMPLETED
            )
            return turn, record_input_keys(conn)

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, batch: HarnessTurn
    ) -> HarnessInput:
        if session.harness == "meiva":
            return await self.meiva.prepare_input(agent, session, batch)
        return await self.harness.sessions[session].prepare_input(agent, session, batch)

    def session_identity(self, session: HarnessSession) -> str:
        if session.harness == "meiva":
            return self.meiva.session_identity(session)
        return self.harness.sessions[session].session_identity(session)

    def withdraw_input(self, session: HarnessSession, key: str) -> None:
        if session.harness == "meiva":
            self.meiva.withdraw_input(session, key)
        else:
            self.harness.sessions[session].withdraw_input(session, key)

    async def observe_event(self, agent: UUID, session: HarnessSession, event: ArpEvent) -> bool:
        if session.harness == "meiva":
            if isinstance(event, ContextUsage):
                self.harness.initial.context_usage_store.record(agent, event)
            if isinstance(event, ModelCallFinished):
                await book_reported_calls(self.writes, agent, (event.call,))
            await self.meiva.observe_event(agent, session, event)
            if (
                isinstance(event, SessionFailed)
                and event.stream_end is not None
                and event.stream_end.reason is StreamEndReason.CONFIGURATION_ERROR
                and (config := self.meiva.config(agent)) is not None
            ):
                self.config_halts[agent] = config
            return False
        await self.harness.sessions[session].observe_event(agent, session, event)
        if isinstance(event, ContextUsage):
            # The CLI sends this after a model call, so a long turn's calls are booked while it runs.
            await self._book_recorded_calls(
                agent, session.harness, (self.session_identity(session),)
            )
        if isinstance(event, TurnCompleted) and session_recycle_reason(event) is not None:
            self.auth_halts[agent] = Harness(session.harness)
            return True
        return False

    async def close_session(self, agent: UUID, session: HarnessSession, *, reason: str) -> None:
        try:
            await self._close(session, reason=reason)
        finally:
            await asyncio.to_thread(self.processes.reap, agent)

    async def kill_harness(self, agent: UUID) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._killers, self.processes.kill, agent)

    async def _close(self, session: HarnessSession, *, reason: str) -> None:
        if session.harness == "meiva":
            await session.close(reason=reason)
        else:
            await self.harness.sessions[session].close_session(session, reason=reason)

    async def _scan(
        self,
        agent: UUID,
        session: HarnessSession,
        *,
        writer_alive: bool,
        analyses: RecordAnalysisBatch,
    ) -> tuple[str | None, RecordScan]:
        if session.harness == "meiva":
            keys = await asyncio.to_thread(startup_keys, self.writes, agent)
            if keys is None:
                return None, RecordScan()
            profile = self.profile_for(agent, "meiva")
            scan = await asyncio.to_thread(
                self.meiva.scan_record, agent, keys, writer_alive=writer_alive
            )
            return (None if profile is None else profile.meiva_thread_id), scan
        adapter = self.harness.sessions[session]
        identity = adapter.session_identity(session)
        scan = await adapter.scan(agent, identity, writer_alive=writer_alive, analyses=analyses)
        return identity, scan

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
            self.harness.clock,
            self.profile_for,
            agent,
            scan.turns,
            scan.gaps,
            analyses=analyses,
        )

    async def catch_up(self, agent: UUID, publishing: Callable[[], bool]) -> bool:
        async with self._catching_up:
            analyses = RecordAnalysisBatch(self.readings.load)
            evidence_of = partial(self._evidence_of, agent, analyses)
            return await catch_up_timeline(
                self.writes,
                self.harness.clock,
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
        if turn.result.harness == "meiva":
            return meiva_evidence(self.meiva.read_turn(agent, turn.result))
        profile = self.profile_for(agent, turn.result.harness)
        if profile is None:
            raise ValueError(f"The {turn.result.harness} record of the Agent is not configured")
        return external_evidence(profile, turn, None, analyses=analyses, input_keys=input_keys)

    async def _book_recorded_calls(
        self, agent: UUID, harness: str, sessions: Iterable[str]
    ) -> None:
        profile = self.profile_for(agent, harness)
        if profile is None or profile.harness == "meiva" or profile.provider_home is None:
            return
        await self.recorded_calls.book(
            agent,
            RecordHome(profile.harness, profile.provider_home),
            sessions,
            fallback_model=profile.fallback_model,
            now=self.harness.clock.now(),
        )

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
            self._left_open, agent, unread, members - consumed
        )
        if not writer_alive:
            if session.harness == "meiva":
                self.meiva.forget_session(session)
            else:
                self.harness.sessions.pop(session).forget_session(session)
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
        for delay in _TAIL_VISIBILITY_WAIT:
            if _matching_terminal(terminal, scan, projected):
                return replace(scan, gaps=projected.gaps)
            await self.harness.clock.asleep(delay)
            session_id, scan, projected = await self._scan_and_commit(
                agent, session, writer_alive=writer_alive, terminal=terminal
            )
        if _matching_terminal(terminal, scan, projected):
            return replace(scan, gaps=projected.gaps)
        gap = projection_gap(
            _projected_harness(session.harness),
            session_id,
            f"turn:{terminal.event.turn_id}",
            "Terminal event has no verified closed record",
            self.harness.clock.now(),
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
            _projected_harness(session.harness),
            session_id or "unopened",
            turn_id,
            keys,
            text,
            self.harness.clock.now(),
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
        event = None if terminal is None else terminal.event
        if isinstance(event, TurnCompleted) and event.committed is not None:
            observation = observe_meiva_turn(event.committed)
            scan = RecordScan((observation,))
            return event.committed.ref.session_id, scan, await self._commit(agent, scan)
        analyses = RecordAnalysisBatch(self.readings.load)
        session_id, scan = await self._scan(
            agent, session, writer_alive=writer_alive, analyses=analyses
        )
        scan = _live_origin(scan, terminal)
        projected = await self._commit(agent, scan, analyses)
        if session.harness == "meiva":
            if not writer_alive or isinstance(event, TurnFaulted):
                await self._book_meiva_calls(agent)
        elif session_id is not None:
            await self._book_recorded_calls(agent, session.harness, (session_id,))
        return session_id, scan, projected

    def _startup_scan(
        self, agent: UUID, keys: tuple[str, ...], analyses: RecordAnalysisBatch
    ) -> RecordScan:
        if is_built_in(self.harness.active_harness(agent)):
            return self.meiva.scan_record(agent, keys, writer_alive=False)
        source = self._current_source(agent)
        if source is None:
            return RecordScan()
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            scoped_keys = read_discovery_key_scope(conn, agent)
        scan = startup_external_scan(
            source,
            keys,
            self._known_sessions(agent, source),
            now=self.harness.clock.now(),
            analyses=analyses,
            agent=agent,
            scoped_keys=scoped_keys,
        )
        # A session is bound before it gets its first input, so the previous Host handed its last
        # inputs to the bound one. Any other is older: when its record cannot be read, that says
        # nothing of these inputs.
        bound = self.harness.initial.bound_sessions(agent, source)
        gaps = tuple(
            replace(gap, input_keys=())
            if gap.input_keys is None and gap.session_id not in bound
            else gap
            for gap in scan.gaps
        )
        return replace(scan, gaps=gaps)

    def _current_source(self, agent: UUID) -> ExternalRecordSource | None:
        profile = self.harness.settings.get(agent)
        if profile is None:
            return None
        home = profile.record_provider_home(profile.harness.value)
        if home is None:
            return None
        return ExternalRecordSource(
            _external_harness(profile.harness.value), home, profile.workspace
        )

    def _known_sessions(self, agent: UUID, source: ExternalRecordSource) -> tuple[str, ...]:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            projected = read_projected_sessions(conn, source.harness)
        return (*self.harness.initial.bound_sessions(agent, source), *projected)

    async def _book_meiva_calls(self, agent: UUID) -> None:
        # A cold Host can start at the beginning because live and recovered calls share call IDs.
        after_seq = 0
        while True:
            try:
                page = await asyncio.to_thread(self.meiva.read_call_page, agent, after_seq)
                if page is None:
                    return
                await asyncio.to_thread(book_model_calls, self.writes, agent, page.calls)
            except (OSError, RuntimeError, SQLiteError, SubprocessError, ValueError) as error:
                logger.error("Could not recover Meiva Harness calls for {}: {}", agent, error)
                return
            if page.unreadable_calls is not None:
                logger.error("Meiva Harness call journal for {}: {}", agent, page.unreadable_calls)
            if page.next_seq is None:
                return
            after_seq = page.next_seq

    async def _book_known_sessions(self, agent: UUID) -> None:
        if is_built_in(self.harness.active_harness(agent)):
            await self._book_meiva_calls(agent)
            return
        source = self._current_source(agent)
        if source is None:
            return
        known = await asyncio.to_thread(self._known_sessions, agent, source)
        await self._book_recorded_calls(agent, source.harness, dict.fromkeys(known))

    async def startup(self, agent: UUID) -> frozenset[int]:
        """Settle what the previous Host left; only an Agent with an unsettled turn needs its
        record read for that."""
        async with self._settling:
            return await self._startup(agent)

    async def _startup(self, agent: UUID) -> frozenset[int]:
        keys = await asyncio.to_thread(startup_keys, self.writes, agent)
        if keys is None:
            return frozenset()
        undecided: frozenset[int] = frozenset()
        if await asyncio.to_thread(self._unsettled, agent):
            analyses = RecordAnalysisBatch(self.readings.load)
            scan = await asyncio.to_thread(self._startup_scan, agent, keys, analyses)
            undecided = await self.recover(agent, scan, analyses)
        await self._book_known_sessions(agent)
        return undecided

    async def decide(self, agent: UUID, undecided: frozenset[int]) -> RecordDrain:
        """Read the record again for inputs that it could not decide about. No session is open."""
        async with self._settling:
            keys = await asyncio.to_thread(startup_keys, self.writes, agent)
            if keys is None:
                return RecordDrain(frozenset(), undecided=undecided)
            analyses = RecordAnalysisBatch(self.readings.load)
            scan = await asyncio.to_thread(self._startup_scan, agent, keys, analyses)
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
            at = turn.active_at or turn.started_at or self.harness.clock.now().isoformat()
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
        now = self.harness.clock.now()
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
        self, agent: UUID, unread: RecordScan, offered: frozenset[int]
    ) -> tuple[frozenset[int], frozenset[int]]:
        """The `offered` inputs that a turn took without a known outcome, and those that nothing
        can be said of yet, from `unread`, the part of a record that tells no outcome.

        A record that cannot be read at all is no evidence about any input, and an open turn is
        none that it was read: a harness reports the start of a turn before it reads the input."""
        keys = {*unread.unfinished, *(key for gap in unread.gaps for key in gap.input_keys or ())}
        whole = any(gap.input_keys is None for gap in unread.gaps)
        if not offered or not (keys or whole):
            return frozenset(), frozenset()
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            batches = read_delivery_batches(conn)
        uncertain = offered.intersection(item for key in keys for item in batches.get(key, ()))
        return uncertain, offered - uncertain if whole else frozenset()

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


def _matching_terminal(terminal: Terminal, scan: RecordScan, committed: ObservationCommit) -> bool:
    started = terminal.started
    if started is not None:
        native = started.provider_turn_id
        if started.record_start is not None and native is None:
            native = f"agy-background:{started.record_start}"
        if native is not None:
            return any(turn.result.provider_turn_id == native for turn in scan.turns)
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


def _live_origin(scan: RecordScan, terminal: Terminal | None) -> RecordScan:
    started = None if terminal is None else terminal.started
    if started is None or started.origin is not TurnOrigin.HARNESS:
        return scan
    native = started.provider_turn_id
    if native is None:
        return scan
    turns = tuple(
        replace(turn, origin="harness")
        if turn.result.harness == "codex" and turn.result.provider_turn_id == native
        else turn
        for turn in scan.turns
    )
    return replace(scan, turns=turns)


def _projected_harness(value: str) -> ProjectedHarness:
    if value == "meiva":
        return value
    return _external_harness(value)


def _external_harness(value: str) -> RecordHarness:
    match value:
        case "claude_code" | "codex" | "antigravity" as harness:
            return harness
        case _:
            raise ValueError(f"Unknown external harness {value!r}")
