"""Translate Meiva Harness checkpoint and process behavior for the delivery lane."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from sqlite3 import Error as SQLiteError
from subprocess import SubprocessError
from typing import override
from uuid import UUID

from base.api_contracts.harness.arp.events import (
    ArpEvent,
    ContextUsage,
    ModelCallFinished,
    SessionFailed,
    StreamEndReason,
    TurnCompleted,
    TurnFaulted,
    TurnStarted,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.session.failure import HarnessConfigurationError
from base.log import logger
from mmhr.agent_host.invocation.composer.input_context import InputContext
from mmhr.agent_host.invocation.external.harness_adapter import HarnessAdapterPort
from mmhr.agent_host.invocation.external.meiva_harness import MeivaHarnessSessions
from mmhr.agent_host.invocation.external.meiva_harness_config import MeivaHarnessConfig
from mmhr.agent_host.invocation.external.meiva_harness_session import MeivaHarnessSession
from mmhr.agent_host.invocation.host_local import HarnessTurn, HostLocalWrites
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    ProjectedTurnStatus,
    RecordScan,
    observe_meiva_turn,
)
from mmhr.agent_host.invocation.provider.context_window import ContextUsageStore
from mmhr.agent_host.invocation.provider.records.record_analysis import RecordAnalysisBatch
from mmhr.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    TurnEvidencePlan,
    meiva_evidence,
)
from mmhr.agent_host.invocation.settlement.model_calls import book_model_calls, book_reported_calls
from mmhr.agent_host.invocation.settlement.projection_store import latest_projected_turn

from .startup import startup_keys


@dataclass(slots=True)
class MeivaHarnessAdapter(HarnessAdapterPort):
    sessions: MeivaHarnessSessions
    writes: HostLocalWrites
    context_usage: ContextUsageStore
    input_context: InputContext
    config_halts: dict[UUID, MeivaHarnessConfig] = field(default_factory=dict)

    @override
    async def ready(self, agent: UUID) -> bool:
        config = self.sessions.config(agent)
        return config is not None and self.config_halts.get(agent) != config

    @override
    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        config = self.sessions.config(agent)
        recall = (
            self.input_context.recalling(first, config)
            if first is not None and config is not None
            else nullcontext()
        )
        with recall:
            return await self.sessions.open_session(agent)

    @override
    async def close_session(self, session: HarnessSession, *, reason: str) -> None:
        await session.close(reason=reason)

    @override
    def forget_session(self, session: HarnessSession) -> None:
        self.sessions.forget_session(session)

    @override
    def cli_pid(self, session: HarnessSession) -> int | None:
        return session.cli_pid if isinstance(session, MeivaHarnessSession) else None

    @override
    async def broken_by_update(self, session: HarnessSession) -> bool:
        return False

    @override
    async def prepare_input(
        self, agent: UUID, session: HarnessSession, batch: HarnessTurn
    ) -> HarnessInput:
        return await self.sessions.prepare_input(agent, session, batch)

    @override
    def session_identity(self, session: HarnessSession) -> str:
        return self.sessions.session_identity(session)

    @override
    def withdraw_input(self, session: HarnessSession, key: str) -> None:
        self.sessions.withdraw_input(session, key)

    @override
    async def observe_event(self, agent: UUID, session: HarnessSession, event: ArpEvent) -> bool:
        if isinstance(event, ContextUsage):
            self.context_usage.record(agent, event)
        if isinstance(event, ModelCallFinished):
            await book_reported_calls(self.writes, agent, (event.call,))
        await self.sessions.observe_event(agent, session, event)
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
        if isinstance(event, TurnCompleted) and event.committed is not None:
            return RecordScan((observe_meiva_turn(event.committed),))
        keys = await asyncio.to_thread(startup_keys, self.writes, agent)
        scan = await asyncio.to_thread(
            self.sessions.scan_record, agent, keys or (), writer_alive=writer_alive
        )
        if not writer_alive or isinstance(event, TurnFaulted):
            await self.book_calls(agent)
        return scan

    @override
    def startup_scan(
        self, agent: UUID, keys: tuple[str, ...], analyses: RecordAnalysisBatch
    ) -> RecordScan:
        return self.sessions.scan_record(agent, keys, writer_alive=False)

    @override
    async def book_calls(self, agent: UUID) -> None:
        # A cold Host can start at the beginning because live and recovered calls share call IDs.
        after_seq = 0
        while True:
            try:
                page = await asyncio.to_thread(self.sessions.read_call_page, agent, after_seq)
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

    @override
    def record_turn_id(self, started: TurnStarted) -> str | None:
        return started.provider_turn_id

    @override
    async def verify_record(self, agent: UUID) -> None:
        config = self.sessions.config(agent)
        if config is None:
            return
        try:
            await asyncio.to_thread(self._verify_checkpoint, agent, config.thread_id)
        except (OSError, RuntimeError, SubprocessError, ValueError) as error:
            self.config_halts[agent] = config
            raise HarnessConfigurationError(str(error)) from error

    def _verify_checkpoint(self, agent: UUID, thread_id: str) -> None:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            latest = latest_projected_turn(
                conn, harness=Harness.MEIVA.value, status=ProjectedTurnStatus.COMPLETED
            )
        if (
            latest is not None
            and latest.result.session_id == thread_id
            and self.sessions.read_turn(agent, latest.result) is None
        ):
            raise ValueError("The projected turn is missing from its Meiva Harness record")

    @override
    async def shutdown_session(self, session: HarnessSession, *, turn_id: str) -> bool:
        # EOF in close_session lets the process seal the active turn before it exits.
        return False

    @override
    def classify_failure(self, agent: UUID, event: ArpEvent) -> bool:
        if (
            isinstance(event, SessionFailed)
            and event.stream_end is not None
            and event.stream_end.reason is StreamEndReason.CONFIGURATION_ERROR
            and (config := self.sessions.config(agent)) is not None
        ):
            self.config_halts[agent] = config
        return False

    @override
    def record_profile(self, agent: UUID, harness: Harness) -> RecordProfile | None:
        config = self.sessions.config(agent)
        if config is None:
            return None
        return RecordProfile("meiva", meiva_thread_id=config.thread_id, fallback_model=config.model)

    @override
    def evidence_plan(
        self,
        agent: UUID,
        turn: ProjectedTurn,
        analyses: RecordAnalysisBatch,
        input_keys: Callable[[], tuple[str, ...]],
    ) -> TurnEvidencePlan:
        return meiva_evidence(self.sessions.read_turn(agent, turn.result))
