"""Shared graph invocation configuration and recoverable turn-error reporting."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph

from agent.checkpoint import CHECKPOINT_INTERVAL_KEY
from agent.graph.hooks.compact import (
    CompactionFailedError,
    compact_failure_note,
    describe_failure,
)
from agent.llm.errors import (
    FatalLLMStreamError,
    FatalProviderError,
    HarnessTurnHaltedError,
    retry_exhausted_error,
)
from agent.state import BaseAgentState
from agent.state_channels import CircuitState
from agent.turn.failure_decision import (
    breaker_already_open,
    circuit_reason,
)
from base.agents.context import MeivaContext
from base.agents.history.delta_read_compat import bind_checkpoint_incarnation
from base.host.boundary.untyped import object_mapping
from base.lm.errors import is_retryable_provider_error
from base.log import logger
from base.native_process.runtime_incarnation import NATIVE_CHECKPOINT_CHANNEL, RuntimeIncarnation

# LangGraph recursion_limit defaults to 25 — far too low for this graph even
# per-turn: one invocation is one TURN, and a turn is a whole work bout (the
# claim → llm → exec cycle repeats until the agent halts), which can run for
# days. `int` has no inf; 2**31-1 keeps the rail effectively unbounded. The
# spec calls this `recursion_limit=∞` ("widest possible runaway protection
# rail").
_RECURSION_LIMIT_INF = 2**31 - 1

# meiva:note
# The `cause` an `llm_turn_aborted` event carries when an operator's stop or restart cut the
# turn; the `meiva-ops-llm-turn-aborted` alert excludes exactly this value.
PLANNED_RESTART = "planned_restart"

# meiva:note
# A turn aborted by a fatal error ends without a turn_end value; dropping the fields here
# keeps a declaration from the aborted turn out of the next one.
_NO_TURN_END: dict[str, object] = {
    "ended_with": None,
    "ended_with_reason": None,
    "turn_end_held_seconds": None,
}


def _open_breaker(
    ctx: MeivaContext,
    agent_id: int,
    exc: FatalProviderError,
    reason: str,
    *,
    occurred_at: datetime | None,
) -> CircuitState:
    """Open the heartbeat circuit breaker for `reason`, with its log line."""
    now = occurred_at if occurred_at is not None else ctx.require_clock().now()
    state = CircuitState(
        open=True,
        reason=reason,
        opened_at=now.isoformat(),
    )
    logger.warning(
        "heartbeat circuit breaker OPEN — reason={reason} status={status}",
        event="circuit_breaker_open",
        agent_id=agent_id,
        reason=reason,
        status=exc.status,
    )
    return state


def _apply_provider_failure(
    input_update: dict[str, object],
    ctx: MeivaContext,
    agent_id: int,
    exc: FatalProviderError,
    reason: str,
    circuit: CircuitState | None,
    *,
    occurred_at: datetime | None,
) -> None:
    """Open the heartbeat circuit breaker for a provider rejection into `input_update`."""
    if breaker_already_open(circuit, reason):
        # The breaker is still open for the same reason from an earlier
        # failed turn — re-opening is idempotent and re-emitting the open
        # event per failed wake is noise (an earlier QA nit). Skip both; the
        # original opened_at is preserved.
        logger.info(
            "heartbeat circuit breaker already open (reason={reason}) — skipping duplicate open",
            event="circuit_breaker_open",
            agent_id=agent_id,
            reason=reason,
            status=exc.status,
        )
        return
    input_update["circuit"] = _open_breaker(ctx, agent_id, exc, reason, occurred_at=occurred_at)


# meiva:note
# Abort the turn, log the error, and wait for new input.
# A provider rejection opens the checkpoint heartbeat circuit. A fresh explicit chat may retry after
# the underlying cause is fixed; original code execution is not resumed.
# `planned_stop` is the host's own fact that an operator's stop or restart is ending it:
# the abort is then the stop's cut, and the event carries `cause=planned_restart` so the
# alert can leave it out; any other abort carries no cause.
async def handle_fatal_llm_error(
    exc: FatalLLMStreamError | FatalProviderError,
    ctx: MeivaContext,
    agent_id: int,
    *,
    circuit: CircuitState | None,
    planned_stop: bool,
    occurred_at: datetime | None = None,
) -> dict[str, object]:
    logger.opt(exception=exc).error(
        "LLM turn aborted (retry cap exhausted or provider rejected) — "
        "agent stays alive and idles for next inbound",
        event="llm_turn_aborted",
        agent_id=agent_id,
        error_class=getattr(exc, "error_class", None),
        provider=getattr(exc, "provider", None),
        status=getattr(exc, "status", None),
        context_overflow=getattr(exc, "context_overflow", None),
        **({"cause": PLANNED_RESTART} if planned_stop else {}),
    )
    reason = (
        circuit_reason(status=exc.status, context_overflow=exc.context_overflow)
        if isinstance(exc, FatalProviderError)
        else None
    )
    # meiva:note
    # halted=True so the claim node waits for the next inbound instead of re-entering
    # the LLM with the same messages in an infinite loop.
    input_update: dict[str, object] = {"halted": True}
    if isinstance(exc, FatalProviderError):
        assert reason is not None  # noqa: S101
        _apply_provider_failure(
            input_update, ctx, agent_id, exc, reason, circuit, occurred_at=occurred_at
        )
    return input_update


def graph_config(
    agent_id: int,
    tags: list[str],
    metadata: dict[str, object],
    checkpoint_interval: int,
    *,
    incarnation: RuntimeIncarnation | None = None,
) -> RunnableConfig:
    """LangGraph invoke config: thread_id + the turn's checkpoint interval + infinite recursion
    limit + the trace fields (run_name / metadata / tags) for backend filtering."""
    config: RunnableConfig = {
        "configurable": {"thread_id": str(agent_id), CHECKPOINT_INTERVAL_KEY: checkpoint_interval},
        "recursion_limit": _RECURSION_LIMIT_INF,
        "run_name": f"meiva-agent-{agent_id}",
        "metadata": metadata,
        "tags": tags,
    }
    return bind_checkpoint_incarnation(config, incarnation)


# meiva:note
# Invocation errors that settle a hosted turn into `halted=True` rather than escaping as an
# unclassified host crash or late resource failure.
def is_settled_invocation_abort(exc: BaseException) -> bool:
    return isinstance(exc, (FatalLLMStreamError, FatalProviderError, CompactionFailedError)) or (
        isinstance(exc, Exception) and is_retryable_provider_error(exc)
    )


# meiva:note
# A single turn's prepared abort survives database-only settlement retries.
@dataclass
class PendingTurnFailure:
    error: FatalLLMStreamError | FatalProviderError | CompactionFailedError
    prepared_update: dict[str, object] | None = None

    # meiva:note
    # Whether the aborted turn leaves the agent a crash corpse for the reaper. A failed compaction
    # leaves the history intact and the agent alive: it idles for its next inbound. A halted harness
    # turn (an exhausted quota, a stalled turn) also leaves the agent alive and idling, halted until a
    # new message (`base/agents/recovery/breaker.py`), so the reaper does not terminate it while it waits.
    # Every other settled abort is a fatal provider or stream failure.
    @property
    def marks_crash(self) -> bool:
        return not isinstance(self.error, (CompactionFailedError, HarnessTurnHaltedError))

    @classmethod
    def from_invocation_error(cls, exc: Exception) -> PendingTurnFailure | None:
        if isinstance(exc, (FatalLLMStreamError, FatalProviderError, CompactionFailedError)):
            return cls(exc)
        if is_retryable_provider_error(exc):
            return cls(retry_exhausted_error(exc))
        return None


# meiva:note
# The breaker state in the checkpoint. A failed read is reported and treated as no state: the
# breaker is then opened again, which is idempotent.
async def _read_circuit(
    graph: CompiledStateGraph[BaseAgentState, MeivaContext, BaseAgentState, BaseAgentState],
    config: RunnableConfig,
) -> CircuitState | None:
    try:
        snapshot = await graph.aget_state(config)
        value = snapshot.values.get("circuit")
        return CircuitState.model_validate(value) if value is not None else None
    except Exception:
        logger.opt(exception=True).warning(
            "reading the circuit breaker state failed; treating the breaker as not open"
        )
        return None


async def settle_turn_failure(
    graph: CompiledStateGraph[BaseAgentState, MeivaContext, BaseAgentState, BaseAgentState],
    checkpointer: object,
    config: RunnableConfig,
    ctx: MeivaContext,
    agent_id: int,
    pending: PendingTurnFailure,
    *,
    planned_stop: bool,
) -> None:
    """Prepare the abort once and settle it into the checkpoint."""

    if pending.prepared_update is None:
        exc = pending.error
        circuit = (
            await _read_circuit(graph, config) if isinstance(exc, FatalProviderError) else None
        )
        if isinstance(exc, CompactionFailedError):
            logger.warning(
                "compaction failed — aborting turn, preserving history for the next inbound",
                event="compact_turn_aborted",
                agent_id=agent_id,
            )
            pending.prepared_update = {
                "halted": True,
                "messages": [compact_failure_note(ctx, describe_failure(exc))],
            }
        else:
            pending.prepared_update = await handle_fatal_llm_error(
                exc,
                ctx,
                agent_id,
                circuit=circuit,
                planned_stop=planned_stop,
            )
    # meiva:note
    # The failed attempt already reported its own ok=False record, so an aborted turn writes
    # no turn_end value: a declaration it carried is dropped here instead of being inherited
    # by the next turn (`agent/graph/claim/turn_end.py`).
    update = {**pending.prepared_update, **_NO_TURN_END}
    if ctx.native_turn is not None:
        seal = ctx.native_turn.checkpoint(final=True)
        snapshot = await graph.aget_state(config)
        if object_mapping(snapshot.values).get(NATIVE_CHECKPOINT_CHANNEL) == seal:
            return
        update[NATIVE_CHECKPOINT_CHANNEL] = seal
    _ = await graph.aupdate_state(config, update)
    from agent.checkpoint import flush_checkpoint

    await flush_checkpoint(checkpointer, agent_id, incarnation=ctx.original_incarnation)
