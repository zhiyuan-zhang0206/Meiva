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


class RecordRecoveryStalled(TypedDict):
    binding_id: str
    source_kind: str
    reason: str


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


# meiva:note
# These payloads carry what the bridge learned, never what it hoped. `settled=None`
# means the adapter never observed the process tree (its provider SDK exposes the pid
# through a private structure), so it is reported as unknown rather than as reaped; a
# close that leaves processes behind names how many. Emit sites: the interrupt pair in
# `agent/graph/claim/harness_interrupt.py:interrupt_engine`, the rest in
# `base/lm/harness/process.py:settle_close` and the session closers that call it.
# meiva:link base/lm/harness/docs/harness.md
class HarnessInterrupt(TypedDict):
    agent_id: int
    settled: bool | None
    turn_id: str | None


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


# meiva:note
# Telemetry payload emitted by agent/runtime/external/session.py on quota abort.
class HarnessQuotaExhausted(TypedDict):
    harness: str
    model: str | None
    requeued_inbound_ids: list[int]
    requeued_count: int
    reason: str


# meiva:note
# Telemetry payload emitted by agent/runtime/external/session.py when a harness turn stalled: no event
# for `silent_seconds`, past the agent's `harness_turn_stall_seconds` (`stall_seconds`).
class HarnessTurnStalled(TypedDict):
    harness: str
    model: str | None
    silent_seconds: float
    stall_seconds: float
    requeued_inbound_ids: list[int]
    requeued_count: int
    reason: str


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
    "harness_interrupt": telemetry_event(
        "harness_interrupt",
        "an external harness turn was interrupted; the adapter's settle answer is carried as "
        "it came back",
        payload=HarnessInterrupt,
        tier="noise",
    ),
    "harness_interrupt_failed": telemetry_event(
        "harness_interrupt_failed",
        "interrupting an external harness turn raised; the durable interrupt row stays pending "
        "and claim dispatches it again on the next pass",
        tier="anomaly",
    ),
    "harness_delivery_pool_timeout": telemetry_event(
        "harness_delivery_pool_timeout",
        "delivering the inbox to an external harness could not borrow a database connection; "
        "nothing was reserved and the same attempt is made again after a short wait",
        tier="anomaly",
    ),
    "harness_unsettled_outcome_failed": telemetry_event(
        "harness_unsettled_outcome_failed",
        "an invocation failed and the outcome of the inputs it had handed to the harness could not "
        "be recorded; they stay claimed and the next harness turn reconciles them against the "
        "harness's record",
        tier="anomaly",
    ),
    "external_acceptance_claim_changed": telemetry_event(
        "external_acceptance_claim_changed",
        "an external harness acknowledgement no longer names the complete current claim cohort",
        tier="noise",
    ),
    "harness_input_reconciled": telemetry_event(
        "harness_input_reconciled",
        "an input handed to an external harness and never acknowledged was judged against the "
        "harness's own durable record: in_context settles it, not_found returns it to the queue to "
        "be delivered again, persisted_undelivered leaves it claimed for the harness to deliver",
        tier="noise",
    ),
    "claude_opening_input_record_confirmed": telemetry_event(
        "claude_opening_input_record_confirmed",
        "a Claude opening input was confirmed by its newly appended transcript row before the "
        "live echo, with the wire UUID and time from the SDK query returning to the confirmation",
        payload=ClaudeOpeningInputRecordConfirmed,
    ),
    "harness_reconcile_failed": telemetry_event(
        "harness_reconcile_failed",
        "the harness has no durable record to ask about inputs handed to it (no session record or "
        "file), or its session could not be retired first, or a record that exists could not be read; "
        "nothing is guessed: the inputs are consumed with the uncertainty marker, or, when an "
        "existing record could not be read, left claimed for the next wake",
        tier="anomaly",
    ),
    "harness_event_stale": telemetry_event(
        "harness_event_stale",
        "a frame of an earlier harness process arrived after a later generation began and was "
        "dropped before it could settle an input or end a turn",
        tier="noise",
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
    "harness_input_requeued": telemetry_event(
        "harness_input_requeued",
        "an external harness refused an input or declared it lost; the inbound went back to the "
        "queue at its original position and is delivered again",
        tier="noise",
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
    "harness_close_residue_gone": telemetry_event(
        "harness_close_residue_gone",
        "every process a failed harness close left running has exited, so the agent's next "
        "session is admitted",
        tier="noise",
    ),
    "harness_close_failed": telemetry_event(
        "harness_close_failed",
        "closing an external harness session raised",
        tier="anomaly",
    ),
    "harness_close_failures": telemetry_event(
        "harness_close_failures",
        "external harness session closes raised while the agent host was running; host-level, "
        "no agent_id: one count over every hosted agent's closes",
        tier="anomaly",
    ),
    "harness_exit_record_failed": telemetry_event(
        "harness_exit_record_failed",
        "a harness session closed cleanly but its child exit status could not be written; the "
        "agent row keeps what it had and NULL still means never observed",
        tier="anomaly",
    ),
    "harness_usage_uncertain": telemetry_event(
        "harness_usage_uncertain",
        "an external harness reported incomplete or ambiguous usage, so the turn carries "
        "observed counters without an exact accounting row",
        tier="anomaly",
    ),
    "harness_usage_log_failed": telemetry_event(
        "harness_usage_log_failed",
        "an external harness turn finished but its usage could not be priced; the reply stands "
        "and the accounting row for that turn is missing",
        tier="anomaly",
    ),
    "harness_control_not_shown": telemetry_event(
        "harness_control_not_shown",
        "a control event of a harness whose timeline is its CLI record (an unconfirmed cancellation) has no place "
        "on that timeline and is logged instead",
        tier="anomaly",
    ),
    "runtime_timeline_timing_coverage": telemetry_event(
        "runtime_timeline_timing_coverage",
        "host runtime timeline coverage for one turn, including matched observations and file-derived times",
    ),
    "runtime_timeline_untimed_record_rows": telemetry_event(
        "runtime_timeline_untimed_record_rows",
        "count of record seal candidates without host observations or bounded file times",
    ),
    "record_recovery_stalled": telemetry_event(
        "record_recovery_stalled",
        "a record source has continuously deferred for at least five minutes",
        payload=RecordRecoveryStalled,
        tier="anomaly",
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
    "runtime_harness_switch_gap": telemetry_event(
        "runtime_harness_switch_gap",
        "a harness switch preserved the verified history cut and reported an unprocessed range",
        tier="anomaly",
    ),
    "harness_live_timeline_failed": telemetry_event(
        "harness_live_timeline_failed",
        "the live read of a harness's CLI record for the running turn failed; the next read tries again",
        tier="anomaly",
    ),
    "harness_record_not_found": telemetry_event(
        "harness_record_not_found",
        "a harness is running but its CLI record file was not found, so nothing of the turn reaches the timeline yet",
        tier="anomaly",
    ),
    "harness_record_unreadable": telemetry_event(
        "harness_record_unreadable",
        "a harness session's record file is there but in a form the reader does not read, so the timeline is empty",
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
    "handoff_instructions_file_failed": telemetry_event(
        "handoff_instructions_file_failed",
        "the handoff instructions could not be saved to the agent's workspace; the first message "
        "carries no pointer to the file, so the agent cannot re-read its instructions after a "
        "compaction",
        tier="anomaly",
    ),
    "harness_notice_failed": telemetry_event(
        "harness_notice_failed",
        "an unsolicited provider report could not be written as an inbound; the report is lost "
        "and the agent that was waiting on it is never told",
        tier="anomaly",
    ),
    "harness_background_work_lost": telemetry_event(
        "harness_background_work_lost",
        "an external harness CLI process was replaced while it held background work (a command, a "
        "sub-agent, a timer); the agent's next input carries a note naming what was lost",
    ),
    "harness_background_work_evicted": telemetry_event(
        "harness_background_work_evicted",
        "the host evicted a hosted runtime whose external CLI still held background work, because "
        "the cache was over its size bound with nothing idle left to evict; its next input "
        "carries a note naming what was lost",
        tier="anomaly",
    ),
    "agy_subagent_descriptor_unreadable": telemetry_event(
        "agy_subagent_descriptor_unreadable",
        "an Antigravity sub-agent descriptor file was not the recorded shape, so that sub-agent's "
        "text and tool calls are not shown on the timeline; the turn is unaffected",
    ),
    "harness_quota_exhausted": telemetry_event(
        "harness_quota_exhausted",
        "an external harness turn aborted on quota exhaustion or rate limit before delivering a reply; "
        "triggering inbox messages were returned to pending and the agent halted until a new message",
        payload=HarnessQuotaExhausted,
        tier="anomaly",
    ),
    "harness_request_blocked": telemetry_event(
        "harness_request_blocked",
        "an external harness turn's request was blocked at the edge before it reached the API (an "
        "egress outage); the turn is retried with backoff and the agent keeps running",
    ),
    "harness_turn_stalled": telemetry_event(
        "harness_turn_stalled",
        "an external harness sent no event past the stall threshold while an input or a turn was "
        "unsettled; the session was retired, unanswered inbox messages were returned to pending and "
        "the agent halted until a new message",
        payload=HarnessTurnStalled,
        tier="anomaly",
    ),
}
