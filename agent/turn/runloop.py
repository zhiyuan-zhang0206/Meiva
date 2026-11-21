"""Shared graph invocation configuration and recoverable turn-error reporting."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph

from agent.graph.hooks.compact import (
    CompactionFailedError,
    compact_failure_note,
    describe_failure,
)
from agent.graph.llm_errors import (
    FatalLLMStreamError,
    FatalProviderError,
    HarnessTurnHaltedError,
    retry_exhausted_error,
)
from agent.startup import CHECKPOINT_INTERVAL_KEY
from agent.state import BaseAgentState
from agent.state_channels import CircuitState
from agent.turn.failure_decision import (
    abort_message,
    breaker_already_open,
    circuit_reason,
    provider_recovery,
)
from base.agents.context import MeivaContext
from base.agents.history.timeline_item import close_turn_timing_update
from base.api_contracts.agent_contract import Harness
from base.events.live.bus import EventBus
from base.events.live.projection import Error
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.errors import is_retryable_provider_error
from base.log import logger
from base.telemetry.audit_events import prepare_event_log, record_audit_reported_async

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
# keeps a declaration from the aborted turn out of the next one. Clearing the harness inputs
# ensures an aborted harness turn leaves no stale synthetic input in the checkpoint.
_NO_TURN_END: dict[str, object] = {
    "ended_with": None,
    "ended_with_reason": None,
    "turn_end_held_seconds": None,
    "harness_inputs": [],
    "harness_view": [],
}


def emit_error_event(
    ctx: MeivaContext,
    agent_id: int,
    content: str,
    *,
    error_class: str | None = None,
    provider: str | None = None,
    status: int | None = None,
    reason: str | None = None,
    blocked: bool = False,
    recovery: str | None = None,
    deferred: list[Error] | None = None,
) -> None:
    """Best-effort single Error event to the frontend SSE channel.

    A context built without a publisher (an embedding caller) has no channel, so the event
    is dropped; a failing emit is logged, never raised over the original exception.
    Hosted failures defer the same typed payload until their durable settlement.
    """
    publisher = ctx.event_publisher
    if publisher is None:
        return
    try:
        error = Error(
            agent_id=agent_id,
            content=content,
            error_class=error_class,
            provider=provider,
            status=status,
            reason=reason,
            blocked=blocked,
            recovery=recovery,
        )
        if deferred is not None:
            deferred.append(error)
        else:
            publisher.emit(error.model_dump_json())
    except Exception:
        # Reporting must not mask the original exception.
        logger.opt(exception=True).warning(
            "emitting the turn Error event for agent {} failed; the frontend does not see it",
            agent_id,
        )


def _model_vendor(ctx: MeivaContext) -> str | None:
    """Vendor key of this turn's model — the account a failure bills to.

    The classifier stamps the same read onto the ``llm_provider_error`` log's
    ``vendor`` field (`agent/graph/llm_errors.py`), so the human-facing
    reports and the machine event name the same account: a DeepSeek balance
    rejection stays ``vendor=deepseek`` even when it surfaced through the
    anthropic-compat path (``provider=anthropic`` — the 2026-09-18 billing
    wave, an earlier task). ``None`` for an unregistered model prefix.
    """
    from base.lm.factory import provider_key_of_model

    return provider_key_of_model(ctx.require_agent().brain.llm_model, catalog=ctx.require_catalog())


async def _record_permanent_reject_outcome(
    ctx: MeivaContext,
    agent_id: int,
    exc: FatalProviderError,
    reason: str,
    occurred_at: datetime | None,
    deferred: list[Error] | None,
) -> None:
    """Count one permanent-class rejection; at the halt threshold trip the breaker.

    `base/agents/recovery/breaker.py` owns the semantics: one permanent rejection stops background wakes until fresh explicit input
    permits another attempt (an earlier task, design #3610 section 12).
    Every halted rejection re-runs the escalation — with automatic recovery
    halted, a further rejected turn was a real claimed inbound (a human or a
    delivery), and deserves one honest escalation; the state writes are
    idempotent. All of it is best-effort: none may mask the provider rejection
    that aborted the turn.
    """
    from base.agents.recovery.breaker import (
        HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS,
        halt_automatic_recovery,
        record_permanent_reject_turn,
    )

    assert ctx.ops_pool is not None  # noqa: S101
    try:
        streak = await record_permanent_reject_turn(ctx.ops_pool, agent_id, reason)
    except Exception:
        logger.opt(exception=True).warning(
            "failed to record a permanent-rejection streak for agent {agent_id}; "
            "the recovery circuit breaker is not updated",
            agent_id=agent_id,
        )
        return
    if streak < HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS:
        return
    try:
        freshly_tripped = await halt_automatic_recovery(ctx.ops_pool, agent_id)
    except Exception:
        freshly_tripped = False
        logger.opt(exception=True).warning(
            "failed to suppress automatic wakes for halted agent {agent_id}",
            agent_id=agent_id,
        )
    if freshly_tripped:
        logger.warning(
            "recovery circuit breaker tripped for agent {agent_id} — automatic "
            "recovery halted after {streak} consecutive permanent provider "
            "rejections (reason={reason})",
            event="recovery_breaker_halt",
            agent_id=agent_id,
            streak=streak,
            reason=reason,
        )
        # The halt itself is already in force; a failed audit write is reported
        # (`audit_write_failed`) instead of aborting the rest of the handling.
        await record_audit_reported_async(
            ctx.ops_pool,
            prepare_event_log(
                event_type="circuit_breaker",
                agent_id=agent_id,
                source="system",
                payload={
                    "action": "halt",
                    "reason": reason,
                    "status": exc.status,
                    "error_class": exc.error_class,
                    "streak": streak,
                },
            ),
        )
    try:
        from agent.db import enqueue_fatal_provider_report_to_nearest_alive_ancestor

        await enqueue_fatal_provider_report_to_nearest_alive_ancestor(
            ctx.ops_pool,
            agent_id,
            db=ctx.require_db(),
            bus=ctx.require_bus(),
            error_class=exc.error_class or "permanent",
            provider=exc.provider,
            vendor=_model_vendor(ctx),
            status=exc.status,
            reason=reason,
            occurred_at=occurred_at if occurred_at is not None else ctx.require_clock().now(),
        )
    except Exception:
        logger.opt(exception=True).warning(
            "failed to enqueue the recovery-halt report to an ancestor",
            agent_id=agent_id,
        )
    emit_error_event(
        ctx,
        agent_id,
        f"{type(exc).__name__}: {exc} Automatic recovery is halted after "
        f"{streak} consecutive permanent provider rejections. Resolve the cause, "
        "then send a new message to try again.",
        error_class=exc.error_class,
        provider=exc.provider,
        status=exc.status,
        reason=reason,
        blocked=True,
        recovery="Resolve the provider rejection, then send a new message.",
        deferred=deferred,
    )


async def _open_breaker(
    ctx: MeivaContext,
    agent_id: int,
    exc: FatalProviderError,
    reason: str,
    *,
    occurred_at: datetime | None,
    emit_reports: bool,
) -> CircuitState:
    """Open the heartbeat circuit breaker for `reason`, with its log line and audit event."""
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
    # Record the breaker-open event as an audit event. The breaker state is
    # already set; a failed audit write is reported (`audit_write_failed`),
    # never allowed to undo or skip the rest of the handling.
    if emit_reports and ctx.ops_pool is not None:
        await record_audit_reported_async(
            ctx.ops_pool,
            prepare_event_log(
                event_type="circuit_breaker",
                agent_id=agent_id,
                source="system",
                payload={
                    "action": "open",
                    "reason": reason,
                    "status": exc.status,
                    "error_class": exc.error_class,
                },
            ),
        )
    return state


async def _apply_provider_failure(
    input_update: dict[str, object],
    ctx: MeivaContext,
    agent_id: int,
    exc: FatalProviderError,
    reason: str,
    circuit: CircuitState | None,
    *,
    occurred_at: datetime | None,
    emit_reports: bool,
    deferred: list[Error] | None,
) -> None:
    """Record a permanent rejection and open the heartbeat circuit breaker into `input_update`."""
    if emit_reports and ctx.ops_pool is not None and exc.error_class == "permanent":
        # Persist the halt even when the checkpoint circuit was already open.
        await _record_permanent_reject_outcome(ctx, agent_id, exc, reason, occurred_at, deferred)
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
    input_update["circuit"] = await _open_breaker(
        ctx, agent_id, exc, reason, occurred_at=occurred_at, emit_reports=emit_reports
    )


# meiva:note
# Abort the turn, report the error, and wait for new input.
# A permanent provider rejection also persists a halt for background wakes and
# opens the checkpoint heartbeat circuit. A fresh explicit chat may retry after
# the underlying cause is fixed; original code execution is not resumed.
# emit_reports=False computes state without repeating notifications.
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
    emit_reports: bool = True,
    deferred: list[Error] | None = None,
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
    is_blocked_provider_failure = (
        isinstance(exc, FatalProviderError) and exc.error_class == "permanent"
    )
    content = abort_message(f"{type(exc).__name__}: {exc}", blocked=is_blocked_provider_failure)
    if emit_reports:
        emit_error_event(
            ctx,
            agent_id,
            content,
            error_class=getattr(exc, "error_class", None),
            provider=getattr(exc, "provider", None),
            status=getattr(exc, "status", None),
            reason=reason,
            blocked=is_blocked_provider_failure,
            recovery=provider_recovery(reason) if reason is not None else None,
            deferred=deferred,
        )
    # meiva:note
    # halted=True so the claim node waits for the next inbound instead of re-entering
    # the LLM with the same messages in an infinite loop.
    input_update: dict[str, object] = {"halted": True}
    if isinstance(exc, FatalProviderError):
        assert reason is not None  # noqa: S101
        await _apply_provider_failure(
            input_update,
            ctx,
            agent_id,
            exc,
            reason,
            circuit,
            occurred_at=occurred_at,
            emit_reports=emit_reports,
            deferred=deferred,
        )
    return input_update


def graph_config(
    agent_id: int, tags: list[str], metadata: dict[str, object], checkpoint_interval: int
) -> RunnableConfig:
    """LangGraph invoke config: thread_id + the turn's checkpoint interval + infinite recursion
    limit + the trace fields (run_name / metadata / tags) for backend filtering."""
    return {
        "configurable": {"thread_id": str(agent_id), CHECKPOINT_INTERVAL_KEY: checkpoint_interval},
        "recursion_limit": _RECURSION_LIMIT_INF,
        "run_name": f"meiva-agent-{agent_id}",
        "metadata": metadata,
        "tags": tags,
    }


# meiva:note
# Invocation errors that settle a hosted turn into `halted=True` with a user-visible `Error`
# event rather than escaping as an unclassified host crash or late resource failure.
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
    reports_started: bool = False
    errors: list[Error] = field(default_factory=list[Error])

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
async def _close_failed_turn_timing(
    graph: CompiledStateGraph[BaseAgentState, MeivaContext, BaseAgentState, BaseAgentState],
    config: RunnableConfig,
    ctx: MeivaContext,
) -> dict[str, object]:
    if ctx.harness is not Harness.MEIVA:
        return {}
    try:
        snapshot = await graph.aget_state(config)
        values: object = snapshot.values
    except Exception:
        logger.opt(exception=True).warning(
            "reading active turn state during failure settlement failed",
            event="turn_failure_timing_read_failed",
        )
        return {}
    if not is_object_dict(values):
        return {}
    active_id = values.get("active_turn_id")
    if not isinstance(active_id, str) or not active_id:
        return {}
    started_at = values.get("active_turn_started_at")
    start_idx = values.get("active_turn_start_idx")
    raw_timings = values.get("turn_timings")
    msgs = values.get("messages")
    end_idx = len(msgs) if is_object_list(msgs) else 0
    close_update = close_turn_timing_update(
        active_turn_id=active_id,
        active_turn_started_at=started_at if isinstance(started_at, str) else None,
        active_turn_start_idx=start_idx if isinstance(start_idx, int) else None,
        turn_timings=(
            [e for e in raw_timings if is_object_dict(e)] if is_object_list(raw_timings) else ()
        ),
        end_idx=end_idx,
        ended_at=ctx.require_clock().now(),
    )
    if close_update:
        close_update["turn_active"] = False
    return close_update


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
    """Prepare the abort once; its host publishes errors after durable turn settlement."""

    if pending.prepared_update is None:
        exc = pending.error
        # meiva:note
        # Read before the reports start: a database-phase timeout that interrupts this read
        # has reported nothing yet, so its retry still reports.
        circuit = (
            await _read_circuit(graph, config) if isinstance(exc, FatalProviderError) else None
        )
        # A database-phase timeout can interrupt preparation after a report
        # committed. Retrying the state calculation must not repeat that wake.
        emit_reports = not pending.reports_started
        pending.reports_started = True
        if isinstance(exc, CompactionFailedError):
            logger.warning(
                "compaction failed — aborting turn, preserving history for the next inbound",
                event="compact_turn_aborted",
                agent_id=agent_id,
            )
            emit_error_event(
                ctx,
                agent_id,
                f"CompactionFailedError: {exc} The turn was aborted and conversation history "
                "was preserved. Send a new message to continue, or request compaction again "
                "after resolving the cause.",
                deferred=pending.errors,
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
                emit_reports=emit_reports,
                deferred=pending.errors,
                planned_stop=planned_stop,
            )
        pending.prepared_update.update(await _close_failed_turn_timing(graph, config, ctx))
    # meiva:note
    # The failed attempt already reported its own ok=False record, so an aborted turn writes
    # no turn_end value: a declaration it carried is dropped here instead of being inherited
    # by the next turn (`agent/graph/claim/turn_end.py`).
    await graph.aupdate_state(config, {**pending.prepared_update, **_NO_TURN_END})
    from agent.checkpoint import flush_checkpoint

    await flush_checkpoint(checkpointer, agent_id)


async def publish_turn_failure(pending: PendingTurnFailure, bus: EventBus) -> None:
    """Deliver the prepared live projection after the host proves its fatal cutoff.

    The invocation publisher has already drained and closed. This uses the same
    owned bus and its finite best-effort transport without restarting a worker.
    Consume the local reports before awaiting: a retry or cancellation must not
    duplicate a notification whose transport outcome is unknown.
    """
    errors, pending.errors = pending.errors, []
    for error in errors:
        try:
            delivered = await bus.publish_best_effort(
                error.model_dump_json(), context="settled turn Error"
            )
            if delivered is None:
                logger.warning("settled turn Error for agent {} was not delivered", error.agent_id)
        except Exception:
            logger.opt(exception=True).warning(
                "publishing the settled turn Error for agent {} failed", error.agent_id
            )
