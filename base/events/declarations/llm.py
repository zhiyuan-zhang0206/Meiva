from __future__ import annotations

from typing import Literal, NotRequired, TypedDict

from base.events.vocabulary import LLM_ERROR_FAMILY, EventSpec, telemetry_event


# meiva:note
# LLM usage events preserve the rates in force at the call and its computed USD cost; readers must not reprice history against the current registry. Calls with unknown prices omit the cost/rate snapshot and set unpriced, while calls is one on every metered call.
# meiva:link base/events/docs/llm-payloads.md
class LlmUsage(TypedDict):
    model: str
    calls: int
    in_total: int
    out_total: int
    cache_read: NotRequired[int]
    cache_write_5m: NotRequired[int]
    cache_write_1h: NotRequired[int]
    cache_write_30m: NotRequired[int]
    reasoning: int
    latency_ms: float | None
    decode_ms: float | None
    cost_usd: float | None
    price_miss: float | None
    price_hit: float | None
    price_out: float | None
    price_write_5m: NotRequired[float]
    price_write_1h: NotRequired[float]
    price_write_30m: NotRequired[float]
    unpriced: int | None
    usage_kind: str
    attribution: str
    source: NotRequired[str]
    parent_call_id: NotRequired[str]
    call_id: NotRequired[str]
    occurred_at: NotRequired[str]
    provider_request_id: NotRequired[str]
    cost_usd_exact: NotRequired[str]
    complete: NotRequired[bool]


# meiva:note
# `ended_with` is why the turn ended, from the closed set in
# `base/agents/observation/ended_with.py`: `no_input` and `budget` are the loop's own
# decision, `done` / `waiting:<object>` / `deferred:time` the agent's declaration. It is
# absent when the loop could not name a reason (a turn that continued past its halt, a
# terminate or restart, an aborted call). A declaration the set cannot hold is recorded as
# `invalid` instead — made and refused, not absent — and the turn continues
# (`turn_end_declaration_rejected` carries the text). Absent is an unlabelled turn, never
# "nothing to defer":
# no production agent is asked to declare yet, so production records read `no_input` and
# `budget` only — count the unlabelled share before reading any other one.
# meiva:link agent/graph/llm/docs/turn-records.md
class TurnEnd(TypedDict):
    ok: bool
    duration_seconds: float
    ended_with: NotRequired[str]
    ended_with_reason: NotRequired[str]


# meiva:note
# A turn that failed every retry and was aborted. `cause` is present only when the host knew why
# the turn was cut: `planned_restart` when an operator's stop or restart (a release wave) ended the
# turn's CLI. An abort without a cause is unexplained and is what the alert reports.
class LlmTurnAborted(TypedDict):
    error_class: str | None
    provider: str | None
    status: int | None
    context_overflow: bool | None
    cause: NotRequired[Literal["planned_restart"]]


# meiva:note
# An agent declared how its turn ended and the record could not use the value: the turn
# carries on and its record says `invalid` instead of the declaration, while the text the
# agent wrote rides here. A rising count is feedback on the vocabulary — the set does not
# cover what agents want to say — not noise to be suppressed.
# meiva:link agent/graph/llm/docs/turn-records.md
class TurnEndDeclarationRejected(TypedDict):
    raw_ended_with: str
    raw_ended_with_reason: str | None
    problem: str


class LlmUsageMeteringFailed(TypedDict):
    model: str
    error_type: str
    failures: int


# meiva:link base/lm/pricing/docs/cache-writes.md
class LlmUsageUnpriced(TypedDict):
    model: str
    cause: Literal["no_price", "no_cache_write_rate"]
    missing_classes: str


class LlmUsageLedgerWriteFailed(TypedDict):
    call_id: str
    reason: Literal["conflict", "database"]
    error_type: str
    failures: int


class LlmRetry(TypedDict):
    outcome: Literal["succeeded", "attempts_exhausted", "budget_exhausted"]
    duration_seconds: float


# meiva:note
# billing is independent of the transient/permanent error class: exhausted credit can require human action in either class. error_type preserves the provider body error.type alone, while error.code may affect billing classification without replacing error_type.
# meiva:link base/events/docs/llm-payloads.md
class LlmProviderError(TypedDict):
    error_class: str
    provider: str
    status: int | None
    error_type: str | None
    fatal: bool
    billing: bool
    vendor: str | None
    model: str


class CompactionCompleted(TypedDict):
    compact_kind: str
    reminder_shown: bool
    compactions: int
    history_chars: int
    summary_chars: int
    summary_history_ratio: float | None


class RuntimeUsageReceiptConflict(TypedDict):
    agent_id: int
    receipt_id: str


class RuntimeUsageIdentitylessPlanner(TypedDict):
    agent_id: int
    receipt_id: str
    count: int


EVENTS: dict[str, EventSpec] = {
    "llm_usage": telemetry_event("llm_usage", "LLM call metering", payload=LlmUsage),
    "turn_end": telemetry_event("turn_end", "one turn finished", payload=TurnEnd),
    "turn_end_declaration_rejected": telemetry_event(
        "turn_end_declaration_rejected",
        "an agent's turn-end declaration was refused (recorded as invalid); the turn continued",
        payload=TurnEndDeclarationRejected,
        tier="anomaly",
    ),
    "llm_usage_metering_failed": telemetry_event(
        "llm_usage_metering_failed",
        "direct model call accounting failed (the call ran; its llm_usage row is dropped)",
        payload=LlmUsageMeteringFailed,
        tier="anomaly",
    ),
    "llm_usage_ledger_write_failed": telemetry_event(
        "llm_usage_ledger_write_failed",
        "synchronous LLM usage commit failed",
        payload=LlmUsageLedgerWriteFailed,
        tier="anomaly",
    ),
    "runtime_usage_receipt_conflict": telemetry_event(
        "runtime_usage_receipt_conflict",
        "two usage reports for the same runtime call disagree with its frozen evidence",
        payload=RuntimeUsageReceiptConflict,
        tier="anomaly",
    ),
    "runtime_usage_identityless_planner": telemetry_event(
        "runtime_usage_identityless_planner",
        "recovered Antigravity metering used exact row bytes for planner records without provider identity",
        payload=RuntimeUsageIdentitylessPlanner,
        tier="anomaly",
    ),
    "llm_usage_unpriced": telemetry_event(
        "llm_usage_unpriced",
        "a completed LLM call had no price in the catalog (unknown model or a missing cache-write rate)",
        payload=LlmUsageUnpriced,
        tier="anomaly",
    ),
    "llm_turn_aborted": telemetry_event(
        "llm_turn_aborted",
        "turn aborted after retries",
        payload=LlmTurnAborted,
        family=LLM_ERROR_FAMILY,
        tier="anomaly",
    ),
    "recovery_breaker_halt": telemetry_event(
        "recovery_breaker_halt",
        "recovery circuit breaker tripped — consecutive permanent provider rejections "
        "halted automatic recovery until a fresh chat or operator recovery (task #3617)",
        tier="anomaly",
    ),
    "compact_turn_aborted": telemetry_event(
        "compact_turn_aborted", "turn aborted because compaction failed", tier="anomaly"
    ),
    "llm_provider_error": telemetry_event(
        "llm_provider_error",
        "LLM provider failure",
        payload=LlmProviderError,
        family=LLM_ERROR_FAMILY,
        tier="anomaly",
    ),
    "thinking_block_sanitized": telemetry_event(
        "thinking_block_sanitized", "thinking block sanitized", tier="noise"
    ),
    "llm_cancelled": telemetry_event("llm_cancelled", "LLM call cancelled", tier="anomaly"),
    "compaction_completed": telemetry_event(
        "compaction_completed",
        "applied context compaction size reduction and completed count",
        payload=CompactionCompleted,
        tier="noise",
    ),
    "compact_request": telemetry_event("compact_request", "compact requested", tier="noise"),
    "auto_compact": telemetry_event("auto_compact", "auto-compact", tier="noise"),
    "compact_reminder": telemetry_event("compact_reminder", "compact reminder", tier="noise"),
    "circuit_breaker_open": telemetry_event(
        "circuit_breaker_open", "heartbeat circuit breaker opened", tier="noise"
    ),
    "circuit_breaker_closed": telemetry_event(
        "circuit_breaker_closed", "heartbeat circuit breaker closed", tier="noise"
    ),
    "heartbeat_circuit_open": telemetry_event(
        "heartbeat_circuit_open", "heartbeat consumed while the breaker is open", tier="noise"
    ),
    "compact_boundary_stamp": telemetry_event(
        "compact_boundary_stamp",
        "compact boundary stamp failed (segment anchor not recorded)",
        tier="noise",
    ),
    "open_questions_unavailable": telemetry_event(
        "open_questions_unavailable",
        "an agent's open questions could not be read; the list was left out of its context",
        tier="noise",
    ),
    "llm_retry": telemetry_event(
        "llm_retry", "LLM retry sequence completion", payload=LlmRetry, tier="observation"
    ),
    "reply_suggestion_gate": telemetry_event(
        "reply_suggestion_gate", "reply suggestion gate probability", tier="noise"
    ),
    "reply_suggestion_gate_failed": telemetry_event(
        "reply_suggestion_gate_failed", "reply suggestion gate call failed", tier="anomaly"
    ),
    "reply_suggestion_model_key_missing": telemetry_event(
        "reply_suggestion_model_key_missing",
        "reply suggestion model has no provider key, suggestions degrade to none",
        tier="anomaly",
    ),
    "reply_suggestion_draft_failed": telemetry_event(
        "reply_suggestion_draft_failed", "reply suggestion draft call failed", tier="anomaly"
    ),
    "reply_suggestion_draft_rejected": telemetry_event(
        "reply_suggestion_draft_rejected", "reply suggestion draft empty or too long", tier="noise"
    ),
}
