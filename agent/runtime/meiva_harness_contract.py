from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from base.agents.context import MeivaContext
from base.api_contracts.agent_contract import TurnFailureReport
from base.lm.harness import BackgroundWork
from base.native_process.runtime_incarnation import CheckpointSeal, StopReceipt, StopRequest
from base.native_process.turn_identity import MeivaHarnessTurn


# meiva:note
# The owner lost its admission while claiming. The caller must stop without changing a
# replacement runtime's state.
class RuntimeOwnershipLostError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class StallTiming:
    scan_interval_s: float
    no_progress_timeout_s: float | None
    unwind_timeout_s: float


@dataclass(frozen=True, slots=True)
class MeivaHarnessObservation:
    sequence: int
    generation: UUID | None
    seal: CheckpointSeal | None


@dataclass(frozen=True, slots=True)
class MeivaHarnessCompletion:
    lifecycle_requested: bool = False
    restart_resumes: bool = False
    idle: bool = False
    aborted: bool = False
    crashed: bool = False
    fatal_reason: str | None = None
    failure_report: TurnFailureReport | None = None


class MeivaHarnessSession(Protocol):
    async def start(self) -> None: ...
    async def submit(self, sequence: int) -> MeivaHarnessObservation | None: ...
    def updates(self) -> AsyncGenerator[MeivaHarnessObservation]: ...
    async def reconcile(
        self, observation: MeivaHarnessObservation, *, planned_stop: bool
    ) -> MeivaHarnessCompletion: ...
    def interrupt(self, request: StopRequest) -> bool: ...
    def background_work(self) -> BackgroundWork: ...
    async def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class MeivaHarnessStopAuthority:
    open_turn: Callable[[int], Awaitable[MeivaHarnessTurn]]
    claim_stall: Callable[[int, float], Awaitable[StopRequest]]
    seal_unwound: Callable[[StopReceipt, StopRequest | None], Awaitable[None]]


class MeivaHarnessSessionFactory(Protocol):
    def session(
        self,
        agent_id: int,
        ctx: MeivaContext,
        timing: StallTiming,
        *,
        stops: MeivaHarnessStopAuthority | None = None,
    ) -> MeivaHarnessSession: ...


type LoadMeivaHarnessFactory = Callable[[], Awaitable[MeivaHarnessSessionFactory]]
