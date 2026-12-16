"""Agent process lifecycle events: spawn, resurrect, terminate, launch, wake, node and halt."""

from __future__ import annotations

from typing import TypedDict

from base.events.vocabulary import EventSpec, telemetry_event


class Halt(TypedDict):
    """`halt` payload — compact/idle detection reads the body."""

    body: str


class ServiceStarted(TypedDict):
    """`service_started` payload — base/log/__init__.py."""

    name: str
    pid: int


class AgentSpawned(TypedDict):
    """`agent_spawned` payload — base/agents/birth/spawn.py."""

    spawner: str  # "user" | "agent:<id>" | "scheduler" | ...
    forked_from: int | None


class HarnessTimingAmbiguous(TypedDict):
    count: int


class ClaudeOpeningInputRecordConfirmed(TypedDict):
    wire_id: str
    submit_to_accept_ms: float


class AgyAcpStartup(TypedDict):
    resumed: bool
    spawn_ms: float
    initialize_ms: float
    open_session_ms: float
    set_model_ms: float
    total_ms: float


class AgyAcpAttributionDegraded(TypedDict):
    turn_id: str
    unresolved_rows: int
    pending_frames: int


class AgyAcpTimerReplyExpired(TypedDict):
    timer_count: int
    foreground_active: bool


class NodeExitEntry(TypedDict):
    """One node's exit inside an aggregated per-turn `node_exit` event."""

    node: str
    outcome: str  # ok | cancelled
    duration_seconds: float


class NodeExit(TypedDict):
    """`node_exit` payload — one aggregated event per graph turn (agent/graph/node_log.py)."""

    count: int
    nodes: list[NodeExitEntry]


class HarnessCloseUnobserved(TypedDict):
    harness: str
    agent_id: int | None


class HarnessCloseSettled(TypedDict):
    harness: str
    agent_id: int | None
    waited_ms: float


class HarnessCloseResidue(TypedDict):
    harness: str
    agent_id: int | None
    remaining: int
    waited_ms: float


class RecoveryBreakerActive(TypedDict):
    count: int


EVENTS: dict[str, EventSpec] = {
    "recovery_breaker_active": telemetry_event(
        "recovery_breaker_active",
        "periodic fleet count of agents halted by the recovery "
        "circuit breaker; emitted only while the count is positive",
        payload=RecoveryBreakerActive,
        tier="anomaly",
        site='services/wake/delivery_watchdog/daemon.py:observe_recovery_halts telemetry.emit("telemetry", ...)',
    ),
    # node / process lifecycle
    "node_enter": telemetry_event(
        "node_enter",
        "LangGraph node entered — sink-filtered out of the event stream (PR #1758); log files only",
        destination="file",
        tier="noise",
    ),
    "node_exit": telemetry_event(
        "node_exit", "LangGraph node exited", payload=NodeExit, tier="noise"
    ),
    "service_started": telemetry_event(
        "service_started",
        "gateway/daemon started",
        payload=ServiceStarted,
        tier="noise",
    ),
    "halt": telemetry_event(
        "halt",
        "turn stopped (idle/compact/system)",
        payload=Halt,
        tier="noise",
    ),
    "agent_spawned": telemetry_event(
        "agent_spawned",
        "agent process started",
        payload=AgentSpawned,
    ),
    # agent lifecycle / state
    "wake_degraded": telemetry_event(
        "wake_degraded",
        "RedisInboundListener wake path degraded (instant pub/sub wake off)",
        tier="anomaly",
    ),
    "wake_restored": telemetry_event(
        "wake_restored",
        "RedisInboundListener wake path recovered (clean consume restored instant wake)",
        tier="noise",
    ),
    "launch_failures": telemetry_event(
        "launch_failures",
        "this start could not read the launch-failure report, so the unlaunched sessions it "
        "recorded stay unreported to the rollout aftermath block",
        tier="anomaly",
    ),
    "claude_opening_input_record_confirmed": telemetry_event(
        "claude_opening_input_record_confirmed",
        "a Claude opening input was confirmed by its newly appended transcript row before the "
        "live echo, with the wire UUID and time from the SDK query returning to the confirmation",
        payload=ClaudeOpeningInputRecordConfirmed,
    ),
    "agy_acp_startup": telemetry_event(
        "agy_acp_startup",
        "an Antigravity ACP process completed startup, with elapsed milliseconds for spawn, "
        "initialize, session/new or session/load, and session/set_model",
        payload=AgyAcpStartup,
        tier="observation",
    ),
    "agy_acp_attribution_degraded": telemetry_event(
        "agy_acp_attribution_degraded",
        "an Antigravity ACP prompt reached its attribution deadline after completion and settled "
        "with only attributed output",
        payload=AgyAcpAttributionDegraded,
        tier="anomaly",
    ),
    "agy_acp_timer_reply_expired": telemetry_event(
        "agy_acp_timer_reply_expired",
        "Antigravity detached timers reached their reply deadlines and released process keepalive",
        payload=AgyAcpTimerReplyExpired,
        tier="anomaly",
    ),
    "harness_close_settled": telemetry_event(
        "harness_close_settled",
        "an external harness session closed and none of its observed processes survived",
        payload=HarnessCloseSettled,
        tier="noise",
    ),
    "harness_close_unobserved": telemetry_event(
        "harness_close_unobserved",
        "an external harness session closed without ever observing its process tree; the "
        "close answers unknown, not settled",
        payload=HarnessCloseUnobserved,
        tier="noise",
    ),
    "harness_close_residue": telemetry_event(
        "harness_close_residue",
        "closing an external harness session left processes running after the settle window",
        payload=HarnessCloseResidue,
        tier="anomaly",
    ),
    "runtime_timeline_timing_coverage": telemetry_event(
        "runtime_timeline_timing_coverage",
        "host runtime timeline coverage for one turn, including matched observations and file-derived times",
    ),
    "antigravity_input_binding_unproven": telemetry_event(
        "antigravity_input_binding_unproven",
        "an Antigravity input association lacked row proof or its committed state blocked export",
        tier="anomaly",
    ),
    "runtime_publication_unattributed": telemetry_event(
        "runtime_publication_unattributed",
        "visible runtime reply rows held for missing or ambiguous publication attribution",
        tier="anomaly",
    ),
    "runtime_harness_switch_failed": telemetry_event(
        "runtime_harness_switch_failed",
        "a harness switch command ended with a failed receipt and kept the current harness",
        tier="anomaly",
    ),
    "harness_record_row_unread": telemetry_event(
        "harness_record_row_unread",
        "a row of a harness CLI's record has a kind the reader does not know and is skipped; "
        "reported once for each kind per process; host-level, no agent_id: the report is "
        "deduplicated across every agent the process reads records for",
        tier="anomaly",
    ),
    "harness_timing_ambiguous": telemetry_event(
        "harness_timing_ambiguous",
        "native reasoning timing has ambiguous record identities; those measurements remain unknown",
        payload=HarnessTimingAmbiguous,
        tier="anomaly",
    ),
    "harness_timing_collection_failed": telemetry_event(
        "harness_timing_collection_failed",
        "native reasoning timing could not be collected; provider execution and the original record remain available",
        tier="anomaly",
    ),
    "harness_timing_record_unavailable": telemetry_event(
        "harness_timing_record_unavailable",
        "the native timing record could not be located; provider execution is unchanged",
        tier="anomaly",
    ),
    "harness_timing_unreadable": telemetry_event(
        "harness_timing_unreadable",
        "the native timing sidecar is unreadable; the original record remains readable with unknown timing",
        tier="anomaly",
    ),
    "harness_reply_key_conflict": telemetry_event(
        "harness_reply_key_conflict",
        "a reply's publication key already names other content; the publication is left as it was",
        tier="anomaly",
    ),
    "harness_timeline_inputs_unmatched": telemetry_event(
        "harness_timeline_inputs_unmatched",
        "inputs in a harness's CLI record match no inbox row within the row cap the read scans; they are not shown",
        tier="anomaly",
    ),
    "harness_registration_renewal_failed": telemetry_event(
        "harness_registration_renewal_failed",
        "an external harness session could not renew its registration",
        tier="anomaly",
    ),
    "harness_registration_unreadable": telemetry_event(
        "harness_registration_unreadable",
        "a harness registration row could not be read during the sweep and is left in place",
        tier="anomaly",
    ),
    "harness_background_work_lost": telemetry_event(
        "harness_background_work_lost",
        "an external harness CLI process was replaced while it held background work (a command, a "
        "sub-agent, a timer); the agent's next input carries a note naming what was lost",
    ),
    "agy_subagent_descriptor_unreadable": telemetry_event(
        "agy_subagent_descriptor_unreadable",
        "an Antigravity sub-agent descriptor file was not the recorded shape, so that sub-agent's "
        "text and tool calls are not shown on the timeline; the turn is unaffected",
    ),
}
