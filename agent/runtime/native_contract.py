from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from langchain_core.messages import BaseMessage

from base.agents.context import MeivaContext
from base.api_contracts.agent_contract import TurnFailureReport
from base.lm.harness import BackgroundWork
from base.native_process.runtime_incarnation import CheckpointSeal, StopReceipt, StopRequest
from base.native_process.turn_identity import NativeTurn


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
class NativeResume:
    checkpoint_id: str
    messages: list[BaseMessage]


@dataclass(frozen=True, slots=True)
class NativeObservation:
    sequence: int
    generation: UUID | None
    seal: CheckpointSeal | None


@dataclass(frozen=True, slots=True)
class NativeCompletion:
    lifecycle_requested: bool = False
    restart_resumes: bool = False
    idle: bool = False
    aborted: bool = False
    crashed: bool = False
    fatal_reason: str | None = None
    failure_report: TurnFailureReport | None = None


class NativeSession(Protocol):
    async def start(self) -> None: ...
    async def resume(self, state: NativeResume) -> None: ...
    async def submit(self, sequence: int) -> NativeObservation | None: ...
    def updates(self) -> AsyncGenerator[NativeObservation]: ...
    async def reconcile(
        self, observation: NativeObservation, *, planned_stop: bool
    ) -> NativeCompletion: ...
    def interrupt(self, request: StopRequest) -> bool: ...
    def background_work(self) -> BackgroundWork: ...
    async def close(self) -> NativeResume | None: ...


@dataclass(frozen=True, slots=True)
class NativeStopAuthority:
    open_turn: Callable[[int], Awaitable[NativeTurn]]
    claim_stall: Callable[[int, float], Awaitable[StopRequest]]
    seal_unwound: Callable[[StopReceipt, StopRequest | None], Awaitable[None]]


class NativeSessionFactory(Protocol):
    def session(
        self,
        agent_id: int,
        ctx: MeivaContext,
        timing: StallTiming,
        *,
        stops: NativeStopAuthority | None = None,
    ) -> NativeSession: ...


type LoadNativeFactory = Callable[[], Awaitable[NativeSessionFactory]]
