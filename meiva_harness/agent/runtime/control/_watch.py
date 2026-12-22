# meiva:note
# Interrupt-in-node RAII.
#
# When entering an interruptible section (the LLM stream or code execution), the node uses
# `async with subscribe_interrupt(...) as event:` to get an asyncio.Event; the context manager
# spawns a background task that polls the admitted Meiva Harness turn's durable stop authority and sets
# the event when a stop for this turn is ready. The node races its work against `event.wait()`
# and aborts when the event fires.
#
# A signal that lands while no node is interruptible stays pending for the next claim pass.
# The watcher aborts the current action. The claim node decides whether to halt on interrupt
# or end the invocation and resume on restart.
#
# The watcher polls on a short cadence (`poll_s`, `INTERRUPT_POLL_S` in production) instead of
# sharing a wake listener with the claim node's idle wait: a watcher whose cancellation is
# swallowed in the cancel-vs-completion race must not hold a resource that the next wake needs.
# Its original service retains a cancellation-lost poll until it returns; stop prevents a later
# poll result from setting the old event.
#
# Container or eval execution without an admitted Meiva Harness turn runs uninterruptibly.
# meiva:link meiva_harness/agent/graph/docs/turn-interrupts.md

import asyncio
import contextlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from uuid import UUID

from base.agents.messages.inbound import InterruptReason, InterruptScope
from base.log import logger
from base.native_process.stop_timing import INTERRUPT_POLL_S
from meiva.support.turn_resources import HostedTurnResources, MeivaHarnessTurn

from ._model import InterruptEvent
from ._plan import (
    WATCHER_EXIT_TIMEOUT_S,
    FailureAction,
    exit_verdict,
    failure_action,
    watcher_fate,
)
from .diagnostics import awaiter_chain_lines


# meiva:note
# Sets `event` when the admitted Meiva Harness turn's stop authority hands this turn a stop, polling it
# every `poll_s`. Between polls it waits on `stop`, so exit is prompt. `stop` is the belt to
# cancellation's braces: a CancelledError can be lost in the cancel-vs-completion race, and a
# watcher that survives its own cancellation would otherwise keep polling. Exit sets `stop` before
# cancelling; the survivor ends at its next loop check, and a request its lingering poll returns
# after `stop` is never delivered.
async def watch_for_interrupt(
    event: InterruptEvent,
    stop: asyncio.Event,
    *,
    poll_s: float,
    meiva_harness_turn: MeivaHarnessTurn,
) -> None:
    while not stop.is_set():
        request = await meiva_harness_turn.poll_stop(None)
        if request is not None and not stop.is_set() and meiva_harness_turn.deliver_stop(request):
            event.set_request(request)
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=poll_s)


# meiva:note
# An invocation's watcher, retained by its original service after a bounded exit.
class _OwnedWatch:
    def __init__(
        self,
        resources: HostedTurnResources,
        meiva_harness_turn: MeivaHarnessTurn,
        agent_id: UUID,
        event: InterruptEvent,
        stop: asyncio.Event,
        exit_timeout_s: float,
    ) -> None:
        self.resources = resources
        self.meiva_harness_turn = meiva_harness_turn
        self.agent_id = agent_id
        self.event = event
        self.stop = stop
        self.exit_timeout_s = exit_timeout_s
        self.error: BaseException | None = None
        self.late = False
        self.retained_at = 0.0

    async def run(self, poll_s: float, scope: InterruptScope) -> None:
        cancelled = False
        try:
            await watch_for_interrupt(
                self.event, self.stop, poll_s=poll_s, meiva_harness_turn=self.meiva_harness_turn
            )
        except asyncio.CancelledError:
            cancelled = True
            raise
        except BaseException as error:
            self.error = error
            action = failure_action(late=self.late, stopped=self.stop.is_set())
            if action is FailureAction.REPORT_TO_SERVICE:
                self.resources.require_service().record_failure(
                    self.resources, error, name=f"interrupt-watcher-{self.agent_id}"
                )
            else:
                logger.opt(exception=error).warning(
                    "interrupt watcher failed during invocation (agent_id={})", self.agent_id
                )
                if (
                    action is FailureAction.WARN_AND_INTERRUPT
                    and scope is not InterruptScope.FOREGROUND
                ):
                    self.event.set(InterruptReason.SYSTEM)
        finally:
            if self.late:
                logger.info(
                    "retained interrupt watcher finished {elapsed:.1f}s after handoff "
                    "(agent_id={agent_id}): {fate}",
                    elapsed=asyncio.get_running_loop().time() - self.retained_at,
                    agent_id=self.agent_id,
                    fate=watcher_fate(self.error, cancelled=cancelled),
                )

    async def finish(self, task: asyncio.Task[None], primary: BaseException | None) -> None:
        self.stop.set()
        task.cancel()
        loop = asyncio.get_running_loop()
        # meiva:note
        # wait_for would wait out a cancelled cleanup; asyncio.wait keeps the bounded return.
        deadline = loop.time() + self.exit_timeout_s
        cancellation: asyncio.CancelledError | None = None
        while not task.done() and loop.time() < deadline:
            try:
                await asyncio.wait({task}, timeout=max(0, deadline - loop.time()))
            except asyncio.CancelledError as error:
                cancellation = error
        if self.event.request is not None:
            self.meiva_harness_turn.settle_stop(
                self.event.request, effective=self.event.effect_confirmed
            )
        verdict = exit_verdict(
            unwound=task.done(), error=self.error, primary=primary, cancellation=cancellation
        )
        if verdict.retain:
            self.late = True
            self.retained_at = loop.time()
            chain = "\n".join(awaiter_chain_lines(task)) or "  <no frames captured>"
            logger.info(
                "subscribe_interrupt watcher did not unwind {timeout}s after cancel "
                "(agent_id={agent_id}) — retained by its service; wedged await chain:\n{chain}",
                timeout=self.exit_timeout_s,
                agent_id=self.agent_id,
                chain=chain,
            )
        if verdict.raised is None:
            return
        if verdict.note is not None:
            verdict.raised.add_note(verdict.note)
        if verdict.cause is None:
            raise verdict.raised
        raise verdict.raised from verdict.cause


# meiva:note
# RAII watch for a durable stop of this agent's admitted Meiva Harness turn, owned by the hosted service.
# Yields the event the node races its work against. Without an admitted Meiva Harness turn the event
# never fires and the wrapped action runs uninterruptibly. On exit (completion, exception or
# cancel) the watcher is stopped and cancelled; if it does not unwind within `exit_timeout_s`, its
# original service keeps the task through stop/join. An unknown in-flight failure reaches the
# caller; a late failure is reported immediately and raised by that service at stop/join, without
# cancelling sibling agents. `poll_s` and `exit_timeout_s` are tuning constants: production keeps
# their defaults, a test passes small values.
# meiva:link meiva_harness/agent/graph/docs/turn-interrupts.md
@asynccontextmanager
async def subscribe_interrupt(
    agent_id: UUID,
    *,
    resources: HostedTurnResources | None,
    poll_s: float = INTERRUPT_POLL_S,
    exit_timeout_s: float = WATCHER_EXIT_TIMEOUT_S,
    scope: InterruptScope = InterruptScope.ALL,
) -> AsyncGenerator[InterruptEvent]:
    event = InterruptEvent()
    meiva_harness_turn = resources.meiva_harness_turn if resources is not None else None
    if resources is None or meiva_harness_turn is None:
        yield event
        return
    service = resources.require_service()
    owned = _OwnedWatch(
        resources, meiva_harness_turn, agent_id, event, asyncio.Event(), exit_timeout_s
    )
    watcher = service.watch(owned.run(poll_s, scope), name=f"interrupt-watcher-{scope}-{agent_id}")
    primary: BaseException | None = None
    try:
        yield event
    except BaseException as error:
        primary = error
        raise
    finally:
        await owned.finish(watcher, primary)
