"""The Host delivery lane's session and durable evidence contract."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol
from uuid import UUID

from base.api_contracts.harness.arp.events import ArpEvent, TurnStarted
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from mmhr.agent_host.invocation.host_local import HarnessTurn
from mmhr.agent_host.invocation.projected_turn import ProjectedTurn, RecordScan
from mmhr.agent_host.invocation.provider.records.record_analysis import RecordAnalysisBatch
from mmhr.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    TurnEvidencePlan,
)


class HarnessAdapterPort(Protocol):
    async def ready(self, agent: UUID) -> bool: ...

    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession: ...

    async def close_session(self, session: HarnessSession, *, reason: str) -> None: ...

    def forget_session(self, session: HarnessSession) -> None: ...

    def cli_pid(self, session: HarnessSession) -> int | None: ...

    async def broken_by_update(self, session: HarnessSession) -> bool: ...

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, batch: HarnessTurn
    ) -> HarnessInput: ...

    def session_identity(self, session: HarnessSession) -> str: ...

    def withdraw_input(self, session: HarnessSession, key: str) -> None: ...

    async def observe_event(self, agent: UUID, session: HarnessSession, event: ArpEvent) -> bool:
        """Observe an event and report whether to retire the session."""
        ...

    async def scan_record(
        self,
        agent: UUID,
        session: HarnessSession,
        *,
        writer_alive: bool,
        event: ArpEvent | None,
        started: TurnStarted | None,
        analyses: RecordAnalysisBatch,
    ) -> RecordScan: ...

    def startup_scan(
        self, agent: UUID, keys: tuple[str, ...], analyses: RecordAnalysisBatch
    ) -> RecordScan:
        """Scan after the Host has reaped the previous writer."""
        ...

    def record_turn_id(self, started: TurnStarted) -> str | None: ...

    async def book_calls(self, agent: UUID) -> None:
        """Catch up independent call records on startup, even without any pending turn."""
        ...

    async def verify_record(self, agent: UUID) -> None:
        """Verify the last completed turn's record before opening a writer."""
        ...

    async def shutdown_session(self, session: HarnessSession, *, turn_id: str) -> bool:
        """Request any in-band shutdown step and say whether to wait for the turn to finish."""
        ...

    def classify_failure(self, agent: UUID, event: ArpEvent) -> bool:
        """Record a harness-specific admission failure and say whether to retire the session."""
        ...

    def record_profile(self, agent: UUID, harness: Harness) -> RecordProfile | None: ...

    def evidence_plan(
        self,
        agent: UUID,
        turn: ProjectedTurn,
        analyses: RecordAnalysisBatch,
        input_keys: Callable[[], tuple[str, ...]],
    ) -> TurnEvidencePlan: ...
