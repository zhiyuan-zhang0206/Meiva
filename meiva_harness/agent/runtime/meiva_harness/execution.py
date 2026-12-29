"""Turn-level no-progress stall guard — one `graph.ainvoke` under a timeout.

The hosted runner's turn-level injection guard: a graph
invocation whose turn-progress clock has shown no activity for
``MEIVA_HOST_TURN_NO_PROGRESS_TIMEOUT_SECONDS`` is aborted instead of hanging
forever under a live heartbeat lease — the failure where an agent claims its
whole inbound queue, then hangs inside ``graph.ainvoke`` while the lease keeps
renewing.

Engineered as module-level functions rather than `AgentHost` methods to keep
``host.py`` inside the 800-line ceiling; also the honest shape — the guard is a
pure input/output function of (graph, agent_id, ctx, config, input) and keeps
no host state.

When a graph-level no-progress timeout is configured, it measures silence.
LangGraph node entry, completed LLM steps and streamed LLM chunks update the
progress clock. Host-local Meiva Harness leaves this timeout disabled. Explicit
stop delivery and bounded cancellation unwind are shared by both policies.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Literal, TypedDict
from uuid import UUID

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph

from base.log import logger
from base.native_process.runtime_incarnation import StopRequest
from meiva_harness.agent.checkpoint import AgentGraph
from meiva_harness.agent.runtime.meiva_harness_contract import (
    MeivaHarnessStopAuthority,
    StallTiming,
)
from meiva_harness.agent.runtime.meiva_harness_faults import (
    HostRestartRequiredError,
    TurnStallTimeoutError,
)
from meiva_harness.context.turn.resources import HostedServiceResources, HostedTurnResources
from meiva_harness.context.turn.run import HarnessContext

from .graph_hooks import MeivaHarnessGraphHooks
from .turn import (
    bind_meiva_harness_turn,
    finish_unwound_meiva_harness_stop,
    request_stalled_meiva_harness_stop,
)


class _InvocationDurability(TypedDict, total=False):
    durability: Literal["sync"]


# meiva:note
# Retrieve a finished foreground invocation's result, recording only unsettled errors into
# `HostedServiceResources` so handled turn aborts do not fail daemon shutdown.
# meiva:link mmhr/docs/services/agent_runner_side/agent_runner_side.md
def _unwrap_invocation_result(
    service: HostedServiceResources,
    scope: HostedTurnResources,
    invoke_task: asyncio.Task[dict[str, object]],
    hooks: MeivaHarnessGraphHooks,
) -> dict[str, object]:
    try:
        return invoke_task.result()
    except asyncio.CancelledError:
        raise
    except BaseException as error:
        if not hooks.is_settled_abort(error):
            service.record_failure(scope, error, name=invoke_task.get_name())
        raise


# meiva:note
# Run one ``graph.ainvoke`` under the turn-level no-progress stall guard.
#
# On stall: the invocation task is cancelled inside the host's bounded unwind
# window (`timing.unwind_timeout_s`). Unwound → `TurnStallTimeoutError` (the
# turn task ends; ``run_turn`` drops the runtime, so the next wake re-runs
# startup reconciliation and waits for new input). Refused →
# `HostRestartRequiredError` (the daemon must exit; the supervisor restarts
# it — rescheduling beside a task that still owns the slot would violate
# one-turn-per-agent).
#
# An EXTERNAL cancellation (the dispatcher's stale-turn scan, force
# terminate, shutdown) lands on THIS task's awaits rather than the graph's,
# because the graph now runs one level down. It is mirrored onto the graph
# task and its unwind is awaited here, so the external cancellation keeps
# exactly the unwinding semantics it had before this guard existed — when
# the graph task WAS the turn task.
async def run_invocation_with_stall_guard(
    graph: AgentGraph,
    agent_id: UUID,
    ctx: HarnessContext,
    config: RunnableConfig,
    input_update: dict[str, object],
    *,
    timing: StallTiming,
    hooks: MeivaHarnessGraphHooks,
    stops: MeivaHarnessStopAuthority | None = None,
    deliver_stop: Callable[[StopRequest], bool] | None = None,
) -> dict[str, object]:
    ctx.turn_progress.mark(agent_id)
    scope = ctx.hosted_resources
    if scope is None:
        raise RuntimeError("a hosted invocation requires its original resource scope")
    service = scope.require_service()
    config, input_update = await bind_meiva_harness_turn(
        scope, ctx, config, input_update, deliver_stop=deliver_stop, stops=stops
    )
    execution: _InvocationDurability = (
        {"durability": "sync"}
        if scope.meiva_harness_turn is not None and isinstance(graph, CompiledStateGraph)
        else {}
    )
    invoke_task = asyncio.create_task(
        graph.ainvoke(  # pyright: ignore[reportUnknownMemberType, reportAssignmentType]
            input_update,  # pyright: ignore[reportArgumentType, reportUnknownMemberType]
            config=config,
            context=ctx,
            **execution,
        ),
        name=f"turn-ainvoke-{agent_id}",
    )
    service.hold_task(scope, invoke_task)
    try:
        return await _monitor_invocation(
            agent_id, ctx, service, scope, invoke_task, timing, hooks, stops
        )
    except asyncio.CancelledError:
        if not invoke_task.done():
            invoke_task.cancel()
            done, _ = await asyncio.wait({invoke_task}, timeout=timing.unwind_timeout_s)
            if invoke_task not in done:
                service.retain_task(scope, invoke_task)
                raise HostRestartRequiredError("graph did not unwind after cancellation") from None
        if not invoke_task.cancelled():
            _unwrap_invocation_result(service, scope, invoke_task, hooks)
        raise


async def _monitor_invocation(
    agent_id: UUID,
    ctx: HarnessContext,
    service: HostedServiceResources,
    scope: HostedTurnResources,
    invoke_task: asyncio.Task[dict[str, object]],
    timing: StallTiming,
    hooks: MeivaHarnessGraphHooks,
    stops: MeivaHarnessStopAuthority | None,
) -> dict[str, object]:
    while True:
        done, _pending = await asyncio.wait(
            {invoke_task},
            timeout=timing.scan_interval_s,
        )
        if invoke_task in done:
            return _unwrap_invocation_result(service, scope, invoke_task, hooks)
        stop = (
            scope.meiva_harness_turn.active_stop if scope.meiva_harness_turn is not None else None
        )
        if stop is not None and ctx.require_clock().now() < stop.deadline:
            continue
        if stop is not None:
            return await _abort_stalled_invocation(
                agent_id,
                service,
                scope,
                invoke_task,
                0.0,
                hooks=hooks,
                stops=stops,
                unwind_timeout_s=timing.unwind_timeout_s,
                stop=stop,
            )
        if timing.no_progress_timeout_s is None:
            continue
        age = ctx.turn_progress.age_s(agent_id)
        if age is not None and age >= timing.no_progress_timeout_s:
            return await _abort_stalled_invocation(
                agent_id,
                service,
                scope,
                invoke_task,
                age,
                hooks=hooks,
                stops=stops,
                unwind_timeout_s=timing.unwind_timeout_s,
            )


# meiva:note
# Cancel a stalled invocation, log the abort, and classify the unwind using `asyncio.wait` (never
# `asyncio.wait_for(asyncio.shield(...))`, whose outer shield hangs when the inner task cancels):
# returns the result if the invocation finished before the cancel landed, raises
# `TurnStallTimeoutError` when it unwound cancelled, and retains the straggler via `retain_task`
# before raising `HostRestartRequiredError` when it refused to unwind.
async def _abort_stalled_invocation(
    agent_id: UUID,
    service: HostedServiceResources,
    scope: HostedTurnResources,
    invoke_task: asyncio.Task[dict[str, object]],
    age_s: float,
    *,
    unwind_timeout_s: float,
    hooks: MeivaHarnessGraphHooks,
    stops: MeivaHarnessStopAuthority | None,
    stop: StopRequest | None = None,
) -> dict[str, object]:
    stalled = stop is None
    if stalled:
        stop = await request_stalled_meiva_harness_stop(
            scope.meiva_harness_turn, stops, unwind_timeout_s
        )
    if invoke_task.done():
        await finish_unwound_meiva_harness_stop(
            scope.meiva_harness_turn, stops, stop, effective=False
        )
        return _unwrap_invocation_result(service, scope, invoke_task, hooks)
    if stalled:
        _log_stall_abort(agent_id, age_s)
    elif stop is not None:
        logger.warning(
            "Meiva Harness stop command {command_id} passed its deadline",
            command_id=stop.command_id,
        )
    invoke_task.cancel()
    done, _pending = await asyncio.wait({invoke_task}, timeout=unwind_timeout_s)
    if invoke_task not in done:
        service.retain_task(scope, invoke_task)
        logger.error(
            "hosted turn for agent {agent_id} did not unwind within the "
            "bounded window after a stall-cancel — the daemon must exit; "
            "the supervisor restarts it",
            event="host_turn_stall_uncancellable",
            agent_id=agent_id,
        )
        raise HostRestartRequiredError(
            f"hosted turn for agent {agent_id} did not unwind after a stall-cancel"
        ) from None
    await finish_unwound_meiva_harness_stop(
        scope.meiva_harness_turn, stops, stop, effective=invoke_task.cancelled()
    )
    try:
        return _unwrap_invocation_result(service, scope, invoke_task, hooks)
    except asyncio.CancelledError:
        raise TurnStallTimeoutError(agent_id) from None


def _log_stall_abort(agent_id: UUID, age_s: float) -> None:
    logger.error(
        "hosted turn for agent {agent_id} made no progress for "
        "{no_progress_s:.0f}s — aborting the invocation; the next wake "
        "waits for fresh input",
        event="host_turn_stall_timeout",
        agent_id=agent_id,
        no_progress_s=age_s,
    )
