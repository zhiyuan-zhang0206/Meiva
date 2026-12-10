# meiva:note
# The plumbing around one invocation's foreground: the interrupt subscriptions, the interrupt request that
# runs beside it, the progress tick, and the timeline drain (`TIMELINE_DRAIN_SECONDS` > `END_WAIT_SECONDS`
# so a closing-row poll reaching its deadline drains cleanly before timeout cancellation).
# It knows nothing about inputs; the foreground run is a callable.
# meiva:link agent/graph/docs/harness-turn.md

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Coroutine, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from functools import partial
from inspect import isawaitable
from typing import Protocol

from agent.runtime.control import interruptible_model, subscribe_interrupt
from agent.runtime.external.stop import ExternalStop, record_stop, request_stop
from base.agents.context import MeivaContext
from base.agents.messages.inbound import InterruptScope
from base.agents.runtime_events.timing import TIMELINE_DRAIN_SECONDS
from base.events.live.projection import Cancelled
from base.lm.harness import (
    BackgroundWaitReporting,
    BridgeEvent,
    ForegroundIdleReporting,
    ForegroundStallProof,
    ForegroundStallReporting,
    HarnessBridge,
)
from base.lm.harness.cancel import CancelReport
from base.lm.harness.engine import HarnessTurn, TurnEngine
from base.log import logger
from base.native_process.runtime_incarnation import StopTarget

# meiva:note
# This tick keeps host custody alive while a harness owns the invocation.
# meiva:link agent/graph/docs/harness-turn.md
PROGRESS_TICK_SECONDS = 60.0


# meiva:link agent/graph/docs/harness-turn.md
class HarnessTimeline(Protocol):
    def note_input_keys(self, keys: Sequence[str]) -> None: ...

    def inbound_committed(
        self, *, human_input: bool = False, cleared: Sequence[int] = ()
    ) -> None: ...

    async def on_event(self, event: BridgeEvent) -> None: ...

    async def flush_text(self) -> None: ...

    async def record_control(self, text: str, *, error: bool = False) -> None: ...

    async def finish(
        self,
        turns: Sequence[HarnessTurn] = (),
        *,
        interrupted: bool = False,
        error: str | None = None,
        input_keys: Sequence[str] = (),
    ) -> None: ...


TimelineEffect = Callable[[], Awaitable[None] | None]


# meiva:link agent/graph/docs/harness-turn.md
class TimelineNotifications:
    def __init__(self, agent_id: int, sink: HarnessTimeline) -> None:
        self.sink = sink
        self._agent_id = agent_id
        self._pending = asyncio.Queue[TimelineEffect | None]()
        self._applying = False
        self.drain_timed_out = False
        self._terminals: deque[Callable[[], None]] = deque()

    def post(self, effect: TimelineEffect) -> None:
        self._pending.put_nowait(effect)

    def post_terminal(self, emit: Callable[[], None]) -> None:
        self._terminals.append(emit)
        self.post(self._emit_terminal)

    def _emit_terminal(self) -> None:
        emit = self._terminals.popleft()
        emit()

    @asynccontextmanager
    async def running(self) -> AsyncGenerator[None]:
        outcome: BaseException | None = None
        try:
            async with asyncio.TaskGroup() as tasks:
                worker = tasks.create_task(
                    self._consume(), name=f"harness-projection-{self._agent_id}"
                )
                try:
                    yield
                except BaseException as error:
                    outcome = error
                if isinstance(outcome, asyncio.CancelledError):
                    self._stop(worker, reason="cancelled", queued=self._pending.qsize())
                else:
                    await self._drain(worker)
        finally:
            while self._terminals:
                await self._apply(self._emit_terminal)
        if outcome is not None:
            raise outcome

    async def _drain(self, worker: asyncio.Task[None]) -> None:
        self._pending.put_nowait(None)
        try:
            async with asyncio.timeout(TIMELINE_DRAIN_SECONDS):
                await asyncio.shield(worker)
        except TimeoutError:
            self._stop(worker, reason="timeout", queued=max(0, self._pending.qsize() - 1))
        except asyncio.CancelledError:
            self._stop(worker, reason="cancelled", queued=max(0, self._pending.qsize() - 1))
            raise

    def _stop(self, worker: asyncio.Task[None], *, reason: str, queued: int) -> None:
        if worker.done():
            return
        _ = worker.cancel()
        if not queued and not self._applying:
            return
        self.drain_timed_out = reason == "timeout"
        logger.warning(
            "harness timeline drain {reason}; stopping unfinished projection work",
            event="harness_live_timeline_failed",
            agent_id=self._agent_id,
            reason=reason,
            queued_notifications=queued,
            notification_in_flight=self._applying,
            terminal_notifications=len(self._terminals),
            drain_budget_seconds=TIMELINE_DRAIN_SECONDS,
        )

    async def _consume(self) -> None:
        while (effect := await self._pending.get()) is not None:
            self._applying = True
            try:
                await self._apply(effect)
            finally:
                self._applying = False

    async def flush_text(self) -> None:
        await self._apply(self.sink.flush_text)

    async def _apply(self, effect: TimelineEffect) -> None:
        try:
            if isawaitable(work := effect()):
                await work
        except Exception:
            logger.opt(exception=True).warning(
                "could not apply a harness timeline notification",
                event="harness_live_timeline_failed",
                agent_id=self._agent_id,
            )


async def sample_background_wait(bridge: TurnEngine, turns: Collection[str], agent_id: int) -> None:
    if isinstance(bridge, BackgroundWaitReporting):
        try:
            _ = await bridge.waiting_on_background(turns)
        except Exception:
            logger.opt(exception=True).warning(
                "agent {agent_id}: background work could not be confirmed for EOF settlement",
                agent_id=agent_id,
            )


async def probe_foreground_idle(
    bridge: TurnEngine,
    turn_ids: Collection[str],
    changed: asyncio.Event,
    agent_id: int,
    *,
    timeout: float,
) -> bool:
    if not isinstance(bridge, ForegroundIdleReporting):
        return False

    return bool(
        await _probe_until_changed(
            partial(bridge.foreground_idle, turn_ids),
            changed,
            agent_id,
            timeout=timeout,
            wake_wins=False,
        )
    )


async def probe_foreground_stall(
    bridge: TurnEngine,
    turn_ids: Collection[str],
    changed: asyncio.Event,
    agent_id: int,
    *,
    accepted_input_watermark: int,
    timeout: float,
) -> ForegroundStallProof | None:
    if not isinstance(bridge, ForegroundStallReporting):
        return None
    return await _probe_until_changed(
        partial(
            bridge.foreground_stall_proof,
            turn_ids,
            accepted_input_watermark=accepted_input_watermark,
        ),
        changed,
        agent_id,
        timeout=timeout,
    )


def current_stall_proof(
    proof: ForegroundStallProof,
    bridge: TurnEngine,
    turns: Collection[str],
    accepted_input_watermark: int,
    *,
    now: float,
) -> bool:
    return (
        isinstance(bridge, ForegroundStallReporting)
        and proof.session_id == bridge.session_id
        and proof.generation == bridge.generation
        and proof.accepted_input_watermark == accepted_input_watermark
        and set(turns) == {proof.turn_id}
        and proof.observed_monotonic <= now < proof.expires_monotonic
    )


async def _probe_until_changed[T](
    inspect: Callable[[], Awaitable[T]],
    changed: asyncio.Event,
    agent_id: int,
    *,
    timeout: float,
    wake_wins: bool = True,
) -> T | None:
    async def probe() -> T | None:
        try:
            return await inspect()
        except Exception:
            logger.opt(exception=True).warning(
                "agent {agent_id}: parent planner state unavailable; keeping stall guard armed",
                agent_id=agent_id,
            )
            return None

    async with asyncio.TaskGroup() as tasks:
        sample = tasks.create_task(probe())
        wake = tasks.create_task(changed.wait())
        done, _ = await asyncio.wait(
            (sample, wake), timeout=timeout, return_when=asyncio.FIRST_COMPLETED
        )
        _ = wake.cancel()
        if sample not in done or (wake_wins and wake in done):
            _ = sample.cancel()
            return None
    return sample.result()


@dataclass(slots=True)
class _DispatchedStop:
    report: CancelReport | None = None
    target: ExternalStop | None = None


async def await_foreground(
    ctx: MeivaContext,
    agent_id: int,
    bridge: TurnEngine,
    projector: TimelineNotifications,
    execute: Callable[[], Awaitable[None]],
    *,
    foreground_turn: Callable[[], tuple[str | None, int]] | None = None,
    terminal_turn: Callable[[StopTarget], bool | None] | None = None,
) -> CancelReport | None:
    resources = ctx.hosted_resources
    async with (
        subscribe_interrupt(
            ctx.ops_pool, agent_id, resources=resources, scope=InterruptScope.LIFECYCLE
        ) as lifecycle,
        subscribe_interrupt(
            ctx.ops_pool, agent_id, resources=resources, scope=InterruptScope.FOREGROUND
        ) as interrupt,
    ):
        dispatch = _DispatchedStop()

        async def request_interrupt() -> None:
            if foreground_turn is not None and interrupt.command_id is not None:
                turn_id, generation = foreground_turn()
                current_generation = bridge.generation
                session_id = (
                    bridge.session_id
                    if isinstance(bridge, HarnessBridge) and current_generation == generation
                    else None
                )
                dispatch.target = await request_stop(
                    ctx, agent_id, interrupt.command_id, turn_id, generation, session_id
                )
                if dispatch.target is None:
                    return
                if generation == current_generation == 0:
                    await record_stop(
                        ctx, agent_id, dispatch.target, state="target_gone", report=None
                    )
                    return
            dispatch.report, error = await interrupt_engine(
                agent_id, bridge, target=dispatch.target
            )
            if dispatch.target is not None:
                await record_stop(
                    ctx, agent_id, dispatch.target, state="unknown", report=dispatch.report
                )

            if error:
                projector.post(
                    partial(
                        projector.sink.record_control,
                        f"Cancellation unconfirmed: {error}",
                        error=True,
                    )
                )

        async def go() -> None:
            await _with_interrupt(execute, interrupt, request_interrupt, agent_id)

        try:
            await interruptible_model(
                _ticking(ctx.turn_progress.mark, agent_id, go(), projector), lifecycle
            )
        finally:
            if dispatch.target is not None and terminal_turn is not None:
                await _settle_external_stop(
                    ctx, agent_id, bridge, dispatch.target, dispatch.report, terminal_turn
                )
        return dispatch.report


async def _settle_external_stop(
    ctx: MeivaContext,
    agent_id: int,
    bridge: TurnEngine,
    target: ExternalStop,
    report: CancelReport | None,
    terminal_turn: Callable[[StopTarget], bool | None],
) -> None:
    if report is None or target.turn_id is None:
        return
    interrupted = terminal_turn(target.turn_target)
    if report.settled is True and not report.remaining and interrupted is not None:
        state = "stopped" if interrupted else "target_gone"
        await record_stop(ctx, agent_id, target, state=state, report=report)
    elif report.remaining and isinstance(bridge, HarnessBridge):
        try:
            await bridge.retire_stop_target(
                target.turn_target, reason="interrupted foreground left residual processes"
            )
        except (OSError, RuntimeError):
            logger.opt(exception=True).warning("could not isolate an interrupted harness")
        close = bridge.last_retirement
        if close is not None and target.turn_target.matches_owner(
            close.generation, close.session_id
        ):
            await record_stop(ctx, agent_id, target, state="unknown", report=report, close=close)


# meiva:note
# A foreground interrupt sends a control request while the event reader remains alive. Only the harness's
# own terminal event ends a turn, so an interrupt changes nothing about when the invocation ends: it ends
# when everything handed over is settled and no turn runs. Inputs not yet in the context at that moment
# are still delivered and settled; they are delivered as a new turn, as in the built-in runtime.
# meiva:link agent/graph/docs/harness-turn.md
async def _with_interrupt(
    execute: Callable[[], Awaitable[None]],
    interrupt: asyncio.Event,
    request_interrupt: Callable[[], Coroutine[None, None, None]],
    agent_id: int,
) -> None:
    async def watch() -> None:
        await interrupt.wait()
        await request_interrupt()

    outcome: BaseException | None = None
    async with asyncio.TaskGroup() as tasks:
        interrupt_task = tasks.create_task(watch(), name=f"harness-interrupt-{agent_id}")
        try:
            await execute()
        except BaseException as error:
            outcome = error
        finally:
            # meiva:link agent/graph/docs/harness-foreground.md
            if not interrupt.is_set() or isinstance(outcome, asyncio.CancelledError):
                _ = interrupt_task.cancel()
        if isinstance(outcome, asyncio.CancelledError):
            raise outcome
    if outcome is not None:
        raise outcome


# meiva:note
# The waited work is captured and raised after the group closes, the way `interruptible_model` does
# it: a TaskGroup wraps a lone body error in an ExceptionGroup, and the node matches a faulted session on
# the error's own type, so the identity has to survive this scope. A cancelled wait keeps its
# CancelledError for the same reason.
# meiva:link agent/graph/docs/harness-turn.md
async def _ticking(
    mark: Callable[[int], None],
    agent_id: int,
    work: Awaitable[None],
    projector: TimelineNotifications,
) -> None:
    async def settle() -> BaseException | None:
        try:
            await work
        except BaseException as error:
            return error
        return None

    async def tick() -> None:
        while True:
            await asyncio.sleep(PROGRESS_TICK_SECONDS)
            mark(agent_id)

    async with asyncio.TaskGroup() as tasks:
        ticker = tasks.create_task(tick(), name=f"harness-progress-{agent_id}")
        checkpoints = tasks.create_task(projector.flush_text(), name=f"harness-timeline-{agent_id}")
        outcome = await settle()
        ticker.cancel()
        checkpoints.cancel()
        with suppress(asyncio.CancelledError):
            await ticker
        with suppress(asyncio.CancelledError):
            await checkpoints
    if outcome is not None:
        raise outcome


# meiva:note
# A confirmed interrupt tells the live view the turn ended. Its committed activities remain visible,
# the passive interrupt note waits in the inbox for the next real input, and the durable interrupt
# stays pending for the next claim pass.
# meiva:link agent/graph/docs/harness-turn.md
def announce_interrupt(ctx: MeivaContext, agent_id: int) -> None:
    assert ctx.event_publisher is not None, "interrupted turn needs ctx.event_publisher"  # noqa: S101
    ctx.event_publisher.emit(Cancelled(agent_id=agent_id).model_dump_json())


# meiva:note
# An interrupt that cannot be delivered is reported, never raised: the durable interrupt row is still
# pending and claim dispatches it on the next pass, while a raise here would turn the user's stop into
# a failed turn. Process observations are diagnostics. The foreground ends only when the executor
# reports a terminal outcome.
# meiva:link agent/graph/docs/harness-turn.md
async def interrupt_engine(
    agent_id: int, bridge: TurnEngine, *, target: ExternalStop | None = None
) -> tuple[CancelReport | None, str | None]:
    try:
        if target is None:
            report = await bridge.interrupt()
        elif isinstance(bridge, HarnessBridge):
            report = await bridge.interrupt_target(target.turn_target)
        else:
            return None, "provider turn identity unavailable"
    except Exception as exc:
        logger.warning(
            "[{label}] {body}",
            label="harness",
            event="harness_interrupt_failed",
            body=f"interrupting agent {agent_id}'s harness turn raised: {exc!r}",
        )
        return None, str(exc) or type(exc).__name__
    logger.info(
        "[{label}] {body}",
        label="harness",
        event="harness_interrupt",
        body=f"requested interruption for agent {agent_id}'s harness turn",
        agent_id=agent_id,
        settled=getattr(report, "settled", None),
        turn_id=getattr(report, "turn_id", None),
    )
    return report if isinstance(report, CancelReport) else None, None
