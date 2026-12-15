from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, replace

from langgraph.checkpoint.base import BaseCheckpointSaver

from agent.checkpoint import AgentGraph, flush_checkpoint
from agent.runtime.native_contract import (
    NativeCompletion,
    NativeObservation,
    NativeResume,
    NativeStopAuthority,
    StallTiming,
)
from base.agents.context import MeivaContext
from base.agents.history.delta_read_compat import (
    retained_reconstruction,
    seed_checkpoint_messages,
    seed_latest_checkpoint_messages,
)
from base.api_contracts.agent_contract import ReconstructionScope
from base.lm.harness import BackgroundWork
from base.native_process.runtime_incarnation import (
    NATIVE_CHECKPOINT_CHANNEL,
    CheckpointSeal,
    StopRequest,
)

from .execution import run_invocation_with_stall_guard
from .graph_hooks import CompleteAbort, NativeGraphHooks


def restart_resumes_turn(result: Mapping[str, object]) -> bool:
    return bool(result["restart_requested"]) and not bool(result["halted"])


type NativeReadScope = ReconstructionScope[BaseCheckpointSaver[str]]
type OpenNativeReadScope = Callable[[str], AbstractContextManager[NativeReadScope | None]]


@dataclass(frozen=True)
class TurnCheckpoints:
    saver: BaseCheckpointSaver[str]
    graph: AgentGraph
    hooks: NativeGraphHooks
    reconstruction: NativeReadScope | None = None
    open_read_scope: OpenNativeReadScope | None = None

    def bind(self, scope: NativeReadScope | None) -> TurnCheckpoints:
        if scope is None:
            return self
        reader = scope.reader()
        return replace(
            self,
            saver=reader,
            graph=self.graph.copy({"checkpointer": reader}),
            reconstruction=scope,
        )

    def session(
        self,
        agent_id: int,
        ctx: MeivaContext,
        timing: StallTiming,
        *,
        stops: NativeStopAuthority | None = None,
    ) -> MeivaRuntimeSession:
        return MeivaRuntimeSession(self, agent_id, ctx, timing, stops)


@dataclass
class _Submission:
    sequence: int
    result: dict[str, object] | CompleteAbort | None = None
    observation: NativeObservation | None = None
    completion: NativeCompletion | None = None


class MeivaRuntimeSession:
    def __init__(
        self,
        checkpoints: TurnCheckpoints,
        agent_id: int,
        ctx: MeivaContext,
        timing: StallTiming,
        stops: NativeStopAuthority | None,
    ) -> None:
        self._checkpoints = checkpoints
        self._agent_id = agent_id
        self._ctx = ctx
        self._timing = timing
        self._stops = stops
        self._resources = ExitStack()
        self._opened = False
        self._closed = False
        self._retained: NativeResume | None = None
        self._reader = False
        self._submission: _Submission | None = None
        self._next_submission = asyncio.Event()
        self._reconcile_lock = asyncio.Lock()
        self._hooks = checkpoints.hooks
        self._config = self._hooks.configure(agent_id, ctx)

    async def start(self) -> None:
        self._open()

    async def resume(self, state: NativeResume) -> None:
        self._open()
        seed_checkpoint_messages(
            self._checkpoints.reconstruction, state.checkpoint_id, state.messages
        )

    def _open(self) -> None:
        if self._closed or self._opened:
            raise RuntimeError("Native session can only be opened once")
        opener = self._checkpoints.open_read_scope
        if opener is not None:
            try:
                scope = self._resources.enter_context(opener(str(self._agent_id)))
                self._checkpoints = self._checkpoints.bind(scope)
            except BaseException:
                self._resources.close()
                raise
        self._opened = True

    async def submit(self, sequence: int) -> NativeObservation | None:
        if not self._opened or self._closed:
            raise RuntimeError("submit requires an open Native session")
        prior = self._submission
        if prior is not None and prior.sequence == sequence:
            return prior.observation
        expected = 1 if prior is None else prior.sequence + 1
        if sequence != expected or (prior is not None and prior.completion is None):
            raise ValueError("Native submit requires the next reconciled turn sequence")
        self._submission = _Submission(sequence)
        self._next_submission.set()
        return None

    async def _run(self, sequence: int) -> dict[str, object] | CompleteAbort:
        try:
            return await run_invocation_with_stall_guard(
                self._checkpoints.graph,
                self._agent_id,
                self._ctx,
                self._config,
                {
                    **({"halted": True} if sequence == 1 else {}),
                    "turn_active": False,
                    "exit_requested": False,
                    "turn_idle": False,
                    "restart_requested": False,
                    "interrupted_by_restart": False,
                },
                timing=self._timing,
                hooks=self._hooks,
                stops=self._stops,
                deliver_stop=self.interrupt,
            )
        except Exception as exc:
            pending = self._hooks.prepare_abort(
                exc,
                self._checkpoints.graph,
                self._checkpoints.saver,
                self._agent_id,
                self._ctx,
                self._config,
            )
            if pending is None:
                raise
            return pending

    async def updates(self) -> AsyncGenerator[NativeObservation]:
        if self._reader:
            raise RuntimeError("Native session has one update reader")
        self._reader = True
        try:
            while not self._closed:
                await self._next_submission.wait()
                self._next_submission.clear()
                submission = self._submission
                if submission is None:
                    raise RuntimeError("Native update has no submission")
                try:
                    result = await self._run(submission.sequence)
                    submission.result = result
                except Exception as error:
                    self._report_error(error)
                    raise
                finally:
                    self._hooks.flush_node_logs(self._agent_id)
                raw_seal = result.get(NATIVE_CHECKPOINT_CHANNEL) if not callable(result) else None
                seal = CheckpointSeal.model_validate(raw_seal) if raw_seal is not None else None
                incarnation = self._ctx.original_incarnation
                generation = incarnation.generation if incarnation is not None else None
                submission.observation = NativeObservation(submission.sequence, generation, seal)
                yield submission.observation
        finally:
            self._reader = False

    async def reconcile(
        self, observation: NativeObservation, *, planned_stop: bool
    ) -> NativeCompletion:
        async with self._reconcile_lock:
            return await self._reconcile(observation, planned_stop=planned_stop)

    async def _reconcile(
        self, observation: NativeObservation, *, planned_stop: bool
    ) -> NativeCompletion:
        submission = self._submission
        if (
            submission is None
            or submission.observation is not observation
            or submission.result is None
        ):
            raise ValueError("Native reconciliation requires the original observation")
        if submission.completion is not None:
            return submission.completion
        try:
            result = submission.result
            if callable(result):
                completion = await result(planned_stop=planned_stop)
            else:
                await self._flush(result)
                restart = bool(result["restart_requested"])
                completion = NativeCompletion(
                    lifecycle_requested=bool(result["exit_requested"]) or restart,
                    restart_resumes=restart_resumes_turn(result),
                    idle=bool(result["turn_idle"]),
                )
            submission.completion = completion
            return completion
        except Exception as error:
            self._report_error(error)
            raise

    async def _flush(self, result: dict[str, object]) -> None:
        await flush_checkpoint(
            self._checkpoints.saver, self._agent_id, incarnation=self._ctx.original_incarnation
        )
        seed_latest_checkpoint_messages(self._checkpoints.reconstruction, result.get("messages"))
        await self._hooks.link_trace(self._checkpoints.graph, self._ctx, self._agent_id)

    def _report_error(self, error: Exception) -> None:
        self._hooks.emit_error(
            self._ctx,
            self._agent_id,
            f"{type(error).__name__}: {error}",
            error_class=type(error).__name__,
        )

    def interrupt(self, request: StopRequest) -> bool:
        turn = self._ctx.native_turn
        return not self._closed and turn is not None and turn.accept_stop(request)

    def background_work(self) -> BackgroundWork:
        return BackgroundWork()

    async def close(self) -> NativeResume | None:
        if self._closed:
            return self._retained
        if self._reader:
            raise RuntimeError("close requires the Native update reader to have unwound")
        self._closed = True
        retained = retained_reconstruction(self._checkpoints.reconstruction)
        self._retained = NativeResume(*retained) if retained is not None else None
        self._resources.close()
        return self._retained
