"""Hosted agent runner: dispatcher, turns, crash recovery and reconcile events."""

from __future__ import annotations

from base.events.vocabulary import EventSpec, telemetry_event

EVENTS: dict[str, EventSpec] = {
    # Hosted runner dispatcher and turns (future/infra/lifecycle/agent-runner-as-server.md).
    "host_stale_running_settled": telemetry_event(
        "host_stale_running_settled",
        "hosted boot settle restored rows a previous host instance left running "
        "without a task (crash / kill -9); carries n = rows settled",
        tier="noise",
    ),
    # Write-side counterpart to wake-time host_config_normalized (task #4306).
    "spawn_config_normalized": telemetry_event(
        "spawn_config_normalized",
        "a spawn request's config_overlay carried a withdrawn llm_model — the "
        "gateway settled it to the registered fallback before the row was "
        "created, and the response carries the receipt (requested, resolved)",
        tier="anomaly",
    ),
    "spawn_overlay_model_normalized": telemetry_event(
        "spawn_overlay_model_normalized",
        "the spawn row INSERT settled a withdrawn llm_model in the overlay to "
        "its registered fallback — the last-mile guard for client paths that "
        "compose the map outside the gateway preflight",
        tier="anomaly",
    ),
    "host_turn_stall_timeout": telemetry_event(
        "host_turn_stall_timeout",
        "the hosted stall guard aborted a graph.ainvoke whose turn clock "
        "(base/agents/observation/turn_progress.py: node enters + completed LLM steps) was "
        "silent past MEIVA_HOST_TURN_NO_PROGRESS_TIMEOUT_SECONDS (turn activity = "
        "node enter, completed LLM step, streamed chunk) — the turn-level "
        "injection guard of task #2417. The invocation was cancelled and "
        "unwound; the row settles to idling; the next wake resumes from the "
        "checkpoint",
        tier="anomaly",
    ),
    "host_turn_stall_uncancellable": telemetry_event(
        "host_turn_stall_uncancellable",
        "a stalled invocation that had been cancelled for the bounded unwind "
        "window REFUSED to unwind (blocked where asyncio cannot interrupt it "
        "— a C call). The host cannot fix this in-process: it signals a "
        "daemon restart so the supervisor recovers the turn from its "
        "checkpoint",
        tier="anomaly",
    ),
    "host_turn_corpse_marked": telemetry_event(
        "host_turn_corpse_marked",
        "a hosted turn crashed and its first unresolved failure was recorded as last_turn_fatal_at",
        tier="anomaly",
    ),
    "corpse_stamp_failed": telemetry_event(
        "corpse_stamp_failed",
        "the host could not record last_turn_fatal_at after a turn crashed",
        tier="anomaly",
    ),
    "inbound_reconcile": telemetry_event(
        "inbound_reconcile", "claimed inbounds consumed after interruption", tier="noise"
    ),
    "launchd_retirement": telemetry_event(
        "launchd_retirement",
        "launchctl print still lists a job after its bootout; the retired job keeps running "
        "the code it was loaded with while its plist is already gone",
        tier="anomaly",
    ),
}
