"""Bind the delivery lane to configured sessions and their durable record readers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from uuid import UUID

from base.agents.birth.harness_cli_login import cli_login
from base.agents.history.runtime_locators import RecordHarness
from base.api_contracts.agent_contract import Harness, is_built_in
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.events import (
    BridgeEvent,
    ContextUsage,
    SessionFailed,
    StreamEndReason,
    TurnCompleted,
    TurnOrigin,
)
from base.lm.harness.faults import session_recycle_reason
from base.lm.harness.protocol import HarnessSession
from base.lm.pricing import PriceBook
from services.agent_runner.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    startup_external_scan,
)
from services.agent_runner.agent_host.invocation.external.meiva_harness import MeivaHarnessSessions
from services.agent_runner.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from services.agent_runner.agent_host.invocation.host_local import HarnessTurn, HostLocalWrites
from services.agent_runner.agent_host.invocation.projected_turn import (
    ProjectedHarness,
    ProjectedTurnStatus,
    ProjectionGap,
    RecordScan,
    TurnObservation,
    projection_gap,
)
from services.agent_runner.agent_host.invocation.provider.usage_record import HostUsageRow
from services.agent_runner.agent_host.invocation.settlement.delivery_store import (
    read_delivery_batches,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
)
from services.agent_runner.agent_host.invocation.settlement.quota_retry import stage_quota_retry

from ..interactions.runtime_overrides import RuntimeHarnesses
from .delivery_session import RecordDrain, Terminal
from .startup import ObservationCommit, ProfileFor, record_observations, startup_keys

_TAIL_VISIBILITY_WAIT = (0.05, 0.15, 0.35)


@dataclass(slots=True)
class HostDrivers:
    writes: HostLocalWrites
    harness: RuntimeHarnesses
    meiva: MeivaHarnessSessions
    prices: PriceBook
    profile_for: ProfileFor
    observe_commit: Callable[[UUID, TurnObservation, Sequence[HostUsageRow]], None] | None = None
    auth_halts: dict[UUID, Harness] = field(default_factory=dict)
    config_halts: dict[UUID, MeivaHarnessConfig] = field(default_factory=dict)
    quota_retries: set[HarnessSession] = field(default_factory=set)

    async def ready(self, agent: UUID) -> bool:
        active = self.harness.active_harness(agent)
        if is_built_in(active):
            config = self.meiva.config(agent)
            return config is not None and self.config_halts.get(agent) != config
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
        if is_built_in(self.harness.active_harness(agent)):
            return await self.meiva.open_session(agent, first)
        return await self.harness.open_session(agent, first)

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, batch: HarnessTurn
    ) -> HarnessInput:
        if session.harness == "meiva":
            return await self.meiva.prepare_input(agent, session, batch)
        quota = self.harness.quota
        if quota is not None:
            warnings = await quota.warn(
                agent, Harness(session.harness), batch.inbound.receipt.inbox_id
            )
            batch = replace(batch, quota_warnings=warnings)
        return await self.harness.sessions[session].prepare_input(agent, session, batch)

    async def observe_event(self, agent: UUID, session: HarnessSession, event: BridgeEvent) -> bool:
        if session.harness == "meiva":
            if isinstance(event, ContextUsage):
                self.harness.initial.context_usage_store.record(agent, event)
            if (
                isinstance(event, SessionFailed)
                and event.stream_end is not None
                and event.stream_end.reason is StreamEndReason.CONFIGURATION_ERROR
                and (config := self.meiva.config(agent)) is not None
            ):
                self.config_halts[agent] = config
            return False
        quota_fault = await self.harness.sessions[session].observe_event(agent, session, event)
        if quota_fault is not None and self.harness.quota is not None:
            provider = Harness(session.harness)
            await self.harness.quota.record_fault(provider, quota_fault)
            if quota_fault.replayable and self.harness.quota.can_retry(agent, provider):
                self.quota_retries.add(session)
        if isinstance(event, TurnCompleted) and session_recycle_reason(event) is not None:
            self.auth_halts[agent] = Harness(session.harness)
            return True
        return quota_fault is not None

    async def close_session(self, agent: UUID, session: HarnessSession, *, reason: str) -> None:
        if session.harness == "meiva":
            await session.close(reason=reason)
        else:
            await self.harness.sessions[session].close_session(agent, session, reason=reason)

    async def _scan(
        self, agent: UUID, session: HarnessSession, *, writer_alive: bool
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
        scan = await adapter.scan(agent, identity, writer_alive=writer_alive)
        return identity, scan

    def _consumed(self, agent: UUID, members: set[int]) -> tuple[frozenset[int], frozenset[int]]:
        if not members:
            return frozenset(), frozenset()
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            found = {
                inbox_id: turn.status
                for inbox_id in members
                if (turn := read_projected_turn_for_inbox(conn, inbox_id)) is not None
            }
        return frozenset(found), frozenset(
            inbox_id
            for inbox_id, status in found.items()
            if status is ProjectedTurnStatus.INTERRUPTED
        )

    async def _commit(self, agent: UUID, scan: RecordScan) -> ObservationCommit:
        commits = await asyncio.to_thread(
            record_observations,
            self.writes,
            self.harness.clock,
            self.profile_for,
            self.prices,
            agent,
            scan.turns,
            scan.gaps,
        )
        if self.observe_commit is not None:
            for commit in commits.turns:
                await asyncio.to_thread(
                    self.observe_commit, agent, commit.observation, commit.usage_rows
                )
        return commits

    async def project(
        self,
        agent: UUID,
        session: HarnessSession,
        *,
        writer_alive: bool,
        terminal: Terminal | None,
        submitted: tuple[HarnessTurn, ...],
    ) -> RecordDrain:
        ambiguous = await self._project_record(
            agent, session, writer_alive=writer_alive, terminal=terminal
        )
        members = {fact.receipt.inbox_id for batch in submitted for fact in batch.members}
        consumed, interrupted = await asyncio.to_thread(self._consumed, agent, members)
        if session in self.quota_retries and (consumed or not writer_alive):
            self.quota_retries.discard(session)
            self._stage_quota_retry(agent, submitted, consumed)
        if not writer_alive and session.harness != "meiva":
            self.harness.sessions.pop(session).forget_session(session)
        return RecordDrain(consumed, ambiguous, interrupted)

    async def _project_record(
        self, agent: UUID, session: HarnessSession, *, writer_alive: bool, terminal: Terminal | None
    ) -> bool:
        session_id, scan, projected = await self._scan_and_commit(
            agent, session, writer_alive=writer_alive, terminal=terminal
        )
        if terminal is None or not _expects_record(terminal):
            return bool(projected.gaps)
        for delay in _TAIL_VISIBILITY_WAIT:
            if _matching_terminal(terminal, scan, projected):
                return bool(projected.gaps)
            await self.harness.clock.asleep(delay)
            session_id, scan, projected = await self._scan_and_commit(
                agent, session, writer_alive=writer_alive, terminal=terminal
            )
        if _matching_terminal(terminal, scan, projected):
            return bool(projected.gaps)
        gap = projection_gap(
            _projected_harness(session.harness),
            session_id,
            f"turn:{terminal.event.turn_id}",
            "Terminal event has no verified closed record",
            self.harness.clock.now(),
        )
        _ = await self._commit(agent, RecordScan(gaps=(gap,)))
        return True

    async def _scan_and_commit(
        self, agent: UUID, session: HarnessSession, *, writer_alive: bool, terminal: Terminal | None
    ) -> tuple[str | None, RecordScan, ObservationCommit]:
        session_id, scan = await self._scan(agent, session, writer_alive=writer_alive)
        scan = _live_origin(scan, terminal)
        return session_id, scan, await self._commit(agent, scan)

    def _stage_quota_retry(
        self, agent: UUID, submitted: tuple[HarnessTurn, ...], consumed: frozenset[int]
    ) -> None:
        if not consumed:
            return
        facts = tuple(
            fact
            for batch in submitted
            for fact in batch.members
            if fact.receipt.inbox_id in consumed
        )
        with self.writes.local_turn_transaction(agent, write=True) as (conn, authority):
            if authority.writable:
                stage_quota_retry(conn, agent, facts)

    def _startup_scan(self, agent: UUID, keys: tuple[str, ...]) -> RecordScan:
        if is_built_in(self.harness.active_harness(agent)):
            return self.meiva.scan_record(agent, keys, writer_alive=False)
        profile = self.harness.settings.get(agent)
        if profile is None:
            return RecordScan()
        sources: list[ExternalRecordSource] = []
        current_home = profile.record_provider_home(profile.harness.value)
        if current_home is not None:
            sources.append(
                ExternalRecordSource(
                    _external_harness(profile.harness.value), current_home, profile.workspace
                )
            )
        handoff = profile.external_handoff
        if (
            handoff is not None
            and handoff.from_provider_home is not None
            and handoff.from_harness != profile.harness.value
        ):
            sources.append(
                ExternalRecordSource(
                    handoff.from_harness, handoff.from_provider_home, profile.workspace
                )
            )
        turns: list[TurnObservation] = []
        gaps: list[ProjectionGap] = []
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            for source in sources:
                scan = startup_external_scan(
                    conn,
                    source,
                    now=self.harness.clock.now(),
                    bound_sessions=self.harness.initial.bound_sessions(agent, source),
                )
                turns.extend(scan.turns)
                gaps.extend(scan.gaps)
        return RecordScan(tuple(turns), tuple(gaps))

    async def startup(self, agent: UUID) -> tuple[int, ...]:
        keys = await asyncio.to_thread(startup_keys, self.writes, agent)
        if keys is None:
            return ()
        scan = await asyncio.to_thread(self._startup_scan, agent, keys)
        committed = await self._commit(agent, scan)
        self.writes.waker.wake(agent)
        if not committed.gaps:
            return ()
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            return tuple(
                inbox_id
                for batch in read_delivery_batches(conn).values()
                for inbox_id in batch
                if read_projected_turn_for_inbox(conn, inbox_id) is None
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
    return bool(committed.turns)


def _live_origin(scan: RecordScan, terminal: Terminal | None) -> RecordScan:
    started = None if terminal is None else terminal.started
    if started is None or started.origin is not TurnOrigin.HARNESS:
        return scan
    native = started.provider_turn_id
    if native is None:
        return scan
    return RecordScan(
        tuple(
            replace(turn, origin="harness")
            if turn.result.harness == "codex" and turn.result.provider_turn_id == native
            else turn
            for turn in scan.turns
        ),
        scan.gaps,
    )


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
