"""Translate external CLI sessions and provider records for the delivery lane."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import override
from uuid import UUID

from base.api_contracts.harness.arp.events import (
    ArpEvent,
    ContextUsage,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.faults import session_recycle_reason
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.session.failure import HarnessConfigurationError
from mmhr.agent_host.invocation.external.harness_adapter import HarnessAdapterPort
from mmhr.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    read_discovery_key_scope,
    startup_external_scan,
    verify_external_turn,
)
from mmhr.agent_host.invocation.external.host_projection_reads import projection_sources
from mmhr.agent_host.invocation.host_local import HarnessTurn, HostLocalWrites
from mmhr.agent_host.invocation.projected_turn import ProjectedTurn, ProjectedTurnStatus, RecordScan
from mmhr.agent_host.invocation.provider.records.agy_record import AGY_BACKGROUND_TURN
from mmhr.agent_host.invocation.provider.records.record_analysis import (
    RecordAnalysisBatch,
    RecordReadings,
)
from mmhr.agent_host.invocation.provider.records.recorded_calls import RecordHome
from mmhr.agent_host.invocation.provider.session_config import HostHarnessConfig
from mmhr.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    TurnEvidencePlan,
    external_evidence,
)
from mmhr.agent_host.invocation.settlement.delivery_store import delivery_keys_after
from mmhr.agent_host.invocation.settlement.model_calls import RecordedCallBooks
from mmhr.agent_host.invocation.settlement.projection_store import (
    latest_projected_turn,
    read_projected_sessions,
    record_input_keys,
)
from mmhr.domain.birth.harness_cli_login import cli_login

from ...interactions.runtime_overrides import RuntimeHarnesses


@dataclass(slots=True)
class ExternalHarnessAdapter(HarnessAdapterPort):
    runtime: RuntimeHarnesses
    writes: HostLocalWrites
    recorded_calls: RecordedCallBooks
    readings: RecordReadings
    auth_halts: dict[UUID, Harness] = field(default_factory=dict)
    config_halts: dict[UUID, HostHarnessConfig] = field(default_factory=dict)

    @override
    async def ready(self, agent: UUID) -> bool:
        profile = self.runtime.settings.get(agent)
        if profile is not None and self.config_halts.get(agent) == profile:
            return False
        halted = self.auth_halts.get(agent)
        if halted is None:
            return True
        if profile is None or profile.harness != halted:
            del self.auth_halts[agent]
            return True
        login = await asyncio.to_thread(
            cli_login,
            halted,
            str(profile.executable),
            environment=profile.environ,
            now=self.runtime.clock.now(),
        )
        if login.signed_in is True:
            _ = self.auth_halts.pop(agent, None)
            return True
        return False

    @override
    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        profile = self.runtime.settings[agent]
        try:
            if first is None:
                return await self.runtime.open_session(agent, first)
            with self.runtime.initial.input_context.recalling(first, profile):
                return await self.runtime.open_session(agent, first)
        except HarnessConfigurationError:
            self.config_halts[agent] = profile
            raise

    @override
    async def close_session(self, session: HarnessSession, *, reason: str) -> None:
        await self.runtime.sessions[session].close_session(session, reason=reason)

    @override
    def forget_session(self, session: HarnessSession) -> None:
        self.runtime.sessions.pop(session).forget_session(session)

    @override
    def cli_pid(self, session: HarnessSession) -> int | None:
        return self.runtime.sessions[session].cli_pid(session)

    @override
    async def broken_by_update(self, session: HarnessSession) -> bool:
        return await self.runtime.sessions[session].broken_by_update(session)

    @override
    async def prepare_input(
        self, agent: UUID, session: HarnessSession, batch: HarnessTurn
    ) -> HarnessInput:
        return await self.runtime.sessions[session].prepare_input(agent, session, batch)

    @override
    def session_identity(self, session: HarnessSession) -> str:
        return self.runtime.sessions[session].session_identity(session)

    @override
    def withdraw_input(self, session: HarnessSession, key: str) -> None:
        self.runtime.sessions[session].withdraw_input(session, key)

    @override
    async def observe_event(self, agent: UUID, session: HarnessSession, event: ArpEvent) -> bool:
        await self.runtime.sessions[session].observe_event(agent, session, event)
        if isinstance(event, ContextUsage):
            # The CLI sends this after a model call, so book calls while a long turn runs.
            await self._book_recorded_calls(
                agent, Harness(session.harness), (self.session_identity(session),)
            )
        return self.classify_failure(agent, event)

    @override
    async def scan_record(
        self,
        agent: UUID,
        session: HarnessSession,
        *,
        writer_alive: bool,
        event: ArpEvent | None,
        started: TurnStarted | None,
        analyses: RecordAnalysisBatch,
    ) -> RecordScan:
        adapter = self.runtime.sessions[session]
        identity = adapter.session_identity(session)
        scan = await adapter.scan(agent, identity, writer_alive=writer_alive, analyses=analyses)
        await self._book_recorded_calls(agent, Harness(session.harness), (identity,))
        return _live_origin(scan, started)

    @override
    def startup_scan(
        self, agent: UUID, keys: tuple[str, ...], analyses: RecordAnalysisBatch
    ) -> RecordScan:
        source = self._current_source(agent)
        if source is None:
            return RecordScan()
        binding = self.runtime.initial.session_binding(agent, source)
        bound = () if binding is None else (binding.session_id,)
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            scoped_keys = read_discovery_key_scope(conn, agent)
            projected = read_projected_sessions(conn, source.harness)
            offered: frozenset[str] = (
                frozenset()
                if binding is None
                else delivery_keys_after(conn, datetime.fromisoformat(binding.created_at))
            )
        scan = startup_external_scan(
            source,
            keys,
            projected,
            now=self.runtime.clock.now(),
            analyses=analyses,
            agent=agent,
            scoped_keys=scoped_keys,
            bound_sessions=bound,
        )
        # A newer session can coexist with unresolved offers from a missing older record.
        # Its readable record is only negative evidence for offers made after it opened.
        return replace(scan, verified_absent=scan.verified_absent & offered)

    def _current_source(self, agent: UUID) -> ExternalRecordSource | None:
        profile = self.runtime.settings.get(agent)
        if profile is None:
            return None
        return projection_sources(profile).get(profile.harness.value)

    def _known_sessions(self, agent: UUID, source: ExternalRecordSource) -> tuple[str, ...]:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            projected = read_projected_sessions(conn, source.harness)
        binding = self.runtime.initial.session_binding(agent, source)
        return projected if binding is None else (binding.session_id, *projected)

    async def _book_recorded_calls(
        self, agent: UUID, harness: Harness, sessions: Iterable[str]
    ) -> None:
        profile = self.record_profile(agent, harness)
        if profile is None or profile.harness == "meiva" or profile.provider_home is None:
            return
        await self.recorded_calls.book(
            agent,
            RecordHome(profile.harness, profile.provider_home),
            sessions,
            fallback_model=profile.fallback_model,
            now=self.runtime.clock.now(),
        )

    @override
    async def book_calls(self, agent: UUID) -> None:
        source = self._current_source(agent)
        if source is None:
            return
        known = await asyncio.to_thread(self._known_sessions, agent, source)
        await self._book_recorded_calls(agent, Harness(source.harness), dict.fromkeys(known))

    @override
    def record_turn_id(self, started: TurnStarted) -> str | None:
        if started.provider_turn_id is None and started.record_start is not None:
            return f"{AGY_BACKGROUND_TURN}{started.record_start}"
        return started.provider_turn_id

    @override
    async def verify_record(self, agent: UUID) -> None:
        profile = self.runtime.settings[agent]
        source = self._current_source(agent)
        turn, keys = await asyncio.to_thread(self._last_completed, agent, profile.harness)
        if source is not None and turn is not None:
            try:
                await asyncio.to_thread(
                    verify_external_turn,
                    source,
                    keys,
                    session_id=turn.result.session_id,
                    turn_key=turn.turn_key,
                    now=self.runtime.clock.now(),
                    analyses=RecordAnalysisBatch(self.readings.load),
                )
            except (OSError, RuntimeError, ValueError) as error:
                self.config_halts[agent] = profile
                raise HarnessConfigurationError(str(error)) from error

    def _last_completed(
        self, agent: UUID, harness: Harness
    ) -> tuple[ProjectedTurn | None, tuple[str, ...]]:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            turn = latest_projected_turn(
                conn, harness=harness.value, status=ProjectedTurnStatus.COMPLETED
            )
            return turn, record_input_keys(conn)

    @override
    async def shutdown_session(self, session: HarnessSession, *, turn_id: str) -> bool:
        _ = await session.interrupt(turn_id=turn_id)
        return True

    @override
    def classify_failure(self, agent: UUID, event: ArpEvent) -> bool:
        if isinstance(event, TurnCompleted) and session_recycle_reason(event) is not None:
            self.auth_halts[agent] = self.runtime.settings[agent].harness
            return True
        return False

    @override
    def record_profile(self, agent: UUID, harness: Harness) -> RecordProfile | None:
        config = self.runtime.record_profile(agent, harness.value)
        source = None if config is None else projection_sources(config).get(harness.value)
        if source is None or config is None:
            return None
        return RecordProfile(
            source.harness,
            provider_home=source.provider_home,
            workspace=source.workspace,
            fallback_model=config.model,
        )

    @override
    def evidence_plan(
        self,
        agent: UUID,
        turn: ProjectedTurn,
        analyses: RecordAnalysisBatch,
        input_keys: Callable[[], tuple[str, ...]],
    ) -> TurnEvidencePlan:
        profile = self.record_profile(agent, Harness(turn.result.harness))
        if profile is None:
            raise ValueError(f"The {turn.result.harness} record of the Agent is not configured")
        return external_evidence(profile, turn, None, analyses=analyses, input_keys=input_keys)


def _live_origin(scan: RecordScan, started: TurnStarted | None) -> RecordScan:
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
