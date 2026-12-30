"""Pure multi-metric OR round planning for the built-in self-evolution schedule."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from base.api_contracts.host.agents.peer_activity import HostPeerActivity
from schedules.plans.self_evolution.config import (
    SelfEvolutionConfig,
    SelfEvolutionState,
    SelfEvolutionThresholds,
    parse_owner_target,
)
from schedules.plans.self_evolution.inline_approvals import (
    InlineApprovalPointer,
    InlineApprovalSummary,
    summarize_inline_approvals,
)
from schedules.plans.self_evolution.peer_activity import (
    PeerActivityCoverage,
    PeerActivityPanel,
    summarize_peer_activity,
)
from schedules.plans.self_evolution.question_answers import (
    QuestionAnswerSummary,
    summarize_question_answers,
)

REAL_MESSAGE_KINDS: Final[frozenset[str]] = frozenset({"user", "question_answer"})
SYNTHETIC_LABEL_PREFIX: Final[str] = "TEST-"
SYNTHETIC_OPERATION_PREFIXES: Final[tuple[str, ...]] = ("smoke-", "probe-", "test-")
_SECONDS_PER_HOUR: Final[float] = 3600.0


def _omit_empty(value: object) -> bool:
    return not value


def _omit_none(value: object) -> bool:
    return value is None


class FleetActivityQuery(BaseModel):
    """Request body sent to `POST /api/fleet/activity`."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    since: str | None = None
    since_by_host: dict[str, str] = Field(default_factory=dict)
    exclude_agents: tuple[str, ...] = ()
    include_messages: bool = True
    include_peer_activity: bool = Field(default=False, exclude_if=_omit_empty)
    peer_exclude_agent: str | int | None = Field(default=None, exclude_if=_omit_none)
    limit_per_host: int = Field(ge=1, le=50000)
    top_agents_limit: int = Field(ge=0, le=100)
    failed_turns_limit: int = Field(ge=0, le=100)


class UserMessageRow(BaseModel):
    """One `UserMessageRecord` returned inside `POST /api/fleet/activity`."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    host: str
    agent: str
    alias: int | None = None
    label: str | None = None
    inbox_id: int
    kind: Literal["user", "question_answer"]
    principal: str
    operation_key: str
    received_at: str
    text: str
    after_inline_question: bool = Field(default=False, exclude_if=_omit_empty)


class ActivityTotals(BaseModel):
    """Fleet-wide summed activity counters (`totals` on `POST /api/fleet/activity`)."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    user_messages: int = Field(default=0, ge=0)
    spawned_agents: int = Field(default=0, ge=0)
    turns: int = Field(default=0, ge=0)
    failed_turns: int = Field(default=0, ge=0)
    active_work_seconds: float = Field(default=0.0, ge=0.0)
    model_calls: int = Field(default=0, ge=0)
    tokens_in: int = Field(default=0, ge=0)
    tokens_out: int = Field(default=0, ge=0)
    tokens_reasoning: int = Field(default=0, ge=0)
    cache_read: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)


class HostActivityMetrics(ActivityTotals):
    """Per-host activity counters (`metrics_by_host[host]` on `POST /api/fleet/activity`)."""

    messages_truncated: bool = False


class AgentActivitySummary(BaseModel):
    """One `top_agents` entry ordered by cost, failed turns, turns, and active work."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    host: str
    agent: str
    alias: int | None = None
    label: str | None = None
    user_messages: int = Field(ge=0)
    turns: int = Field(ge=0)
    failed_turns: int = Field(ge=0)
    active_work_seconds: float = Field(ge=0.0)
    model_calls: int = Field(ge=0)
    tokens_in: int = Field(ge=0)
    tokens_out: int = Field(ge=0)
    cache_read: int = Field(ge=0)
    cost_usd: float = Field(ge=0.0)


class FailedTurnSample(BaseModel):
    """One recent failed or interrupted turn returned in `failed_turn_samples`."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    host: str
    agent: str
    alias: int | None = None
    label: str | None = None
    turn_key: str
    status: Literal["failed", "interrupted"]
    started_at: str | None = None
    ended_at: str


class FleetActivitySnapshot(BaseModel):
    """Response payload from `POST /api/fleet/activity`."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    observed_at: str
    messages: tuple[UserMessageRow, ...] = ()
    metrics_by_host: dict[str, HostActivityMetrics] = Field(default_factory=dict)
    totals: ActivityTotals = Field(default_factory=ActivityTotals)
    top_agents: tuple[AgentActivitySummary, ...] = ()
    failed_turn_samples: tuple[FailedTurnSample, ...] = ()
    host_watermarks: dict[str, str | None] = Field(default_factory=dict)
    unavailable_hosts: tuple[str, ...] = ()
    peer_activity: dict[str, HostPeerActivity] = Field(default_factory=dict)


class ActivitySummary(BaseModel):
    """Diagnostic summary written to `activity-summary.json` for one triggered batch."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    batch_id: str
    observed_at: str
    triggered_by: tuple[str, ...]
    thresholds: SelfEvolutionThresholds
    totals: ActivityTotals
    metrics_by_host: dict[str, HostActivityMetrics]
    top_agents: tuple[AgentActivitySummary, ...]
    failed_turn_samples: tuple[FailedTurnSample, ...]
    question_answers: QuestionAnswerSummary
    inline_approvals: InlineApprovalSummary | None = None
    peer_activity: PeerActivityPanel
    unavailable_hosts: list[str]


class BatchManifest(BaseModel):
    """Audit summary written alongside `user-messages.jsonl` and `activity-summary.json`."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    batch_id: str
    observed_at: str
    round: int
    triggered_by: tuple[str, ...]
    message_count: int
    counts_by_host: dict[str, int]
    earliest_received_at: str | None
    latest_received_at: str | None
    messages_path: str
    activity_summary_path: str
    unavailable_hosts: list[str]
    host_watermarks: dict[str, str | None]
    host_cursors_after: dict[str, str]
    window_started_at_before: str | None
    window_started_at_after: str
    peer_activity: PeerActivityCoverage


class WaitDecision(BaseModel):
    """No-op decision when no enabled threshold is crossed."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    kind: Literal["wait"] = "wait"
    user_messages: int
    turns: int
    spawned_agents: int
    cost_usd: float
    active_work_hours: float
    counts_by_host: dict[str, int]
    unavailable_hosts: list[str]
    initialize_window_to: str | None = None


class TriggerDecision(BaseModel):
    """Action decision to export batch files, advance reachable cursors, and wake owner."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    kind: Literal["trigger"] = "trigger"
    batch_id: str
    triggered_by: tuple[str, ...]
    messages: tuple[UserMessageRow, ...]
    activity_summary: ActivitySummary
    manifest: BatchManifest
    next_state: SelfEvolutionState
    wake_prompt: str


type RoundDecision = WaitDecision | TriggerDecision


def _parse_utc(timestamp: str) -> datetime:
    parsed = datetime.fromisoformat(timestamp)
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp must include timezone offset: {timestamp!r}")
    return parsed.astimezone(UTC)


def build_fleet_activity_query(
    config: SelfEvolutionConfig, state: SelfEvolutionState
) -> FleetActivityQuery:
    """Build the incremental per-host query for `POST /api/fleet/activity`."""
    owner = parse_owner_target(config.owner_agent)
    return FleetActivityQuery(
        since=None,
        since_by_host=dict(sorted(state.host_cursors.items())),
        exclude_agents=tuple(config.exclude_agents()),
        include_messages=True,
        include_peer_activity=True,
        peer_exclude_agent=owner if isinstance(owner, int) else str(owner),
        limit_per_host=config.limit_per_host,
        top_agents_limit=config.top_agents_limit,
        failed_turns_limit=config.failed_turns_limit,
    )


def is_real_user_message(row: UserMessageRow) -> bool:
    """Keep real `user` and `question_answer` messages; drop empty and synthetic probes."""
    if row.kind not in REAL_MESSAGE_KINDS:
        return False
    stripped = row.text.strip()
    if not stripped or stripped.startswith("<!--"):
        return False
    if row.label is not None and row.label.startswith(SYNTHETIC_LABEL_PREFIX):
        return False
    return not row.operation_key.startswith(SYNTHETIC_OPERATION_PREFIXES)


def advance_cursors(current: Mapping[str, str], snapshot: FleetActivitySnapshot) -> dict[str, str]:
    """Advance cursors strictly for reachable hosts with a newer non-null watermark.

    Hosts listed in `snapshot.unavailable_hosts` or reporting a `None` watermark keep their
    existing cursor unchanged so no activity is skipped when an offline host returns.
    """
    updated = dict(current)
    unavailable = set(snapshot.unavailable_hosts)
    for host, watermark in sorted(snapshot.host_watermarks.items()):
        if host in unavailable or watermark is None:
            continue
        existing = updated.get(host)
        if existing is None or _parse_utc(watermark) > _parse_utc(existing):
            updated[host] = watermark
    return updated


def _format_batch_id(observed_at: str, round_number: int) -> str:
    """Return a deterministic, filesystem-safe batch identifier for one round."""
    stamp = _parse_utc(observed_at).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-r{round_number:04d}"


def evaluate_thresholds(
    thresholds: SelfEvolutionThresholds,
    *,
    filtered_user_messages: int,
    totals: ActivityTotals,
    observed_at: str,
    window_started_at: str | None,
) -> tuple[str, ...]:
    """Return every enabled threshold crossed by the current snapshot (OR semantics)."""
    matched: list[str] = []
    if (
        thresholds.min_user_messages is not None
        and filtered_user_messages >= thresholds.min_user_messages
    ):
        matched.append(f"user_messages: {filtered_user_messages} >= {thresholds.min_user_messages}")
    if thresholds.min_turns is not None and totals.turns >= thresholds.min_turns:
        matched.append(f"turns: {totals.turns} >= {thresholds.min_turns}")
    if (
        thresholds.min_spawned_agents is not None
        and totals.spawned_agents >= thresholds.min_spawned_agents
    ):
        matched.append(
            f"spawned_agents: {totals.spawned_agents} >= {thresholds.min_spawned_agents}"
        )
    if thresholds.min_cost_usd is not None and totals.cost_usd >= thresholds.min_cost_usd:
        matched.append(f"cost_usd: {totals.cost_usd:.2f} >= {thresholds.min_cost_usd:.2f}")
    if (
        thresholds.min_output_tokens is not None
        and totals.tokens_out >= thresholds.min_output_tokens
    ):
        matched.append(f"output_tokens: {totals.tokens_out} >= {thresholds.min_output_tokens}")
    active_hours = totals.active_work_seconds / _SECONDS_PER_HOUR
    if (
        thresholds.min_active_work_hours is not None
        and active_hours >= thresholds.min_active_work_hours
    ):
        matched.append(
            f"active_work_hours: {active_hours:.2f} >= {thresholds.min_active_work_hours:.2f}"
        )
    has_activity = filtered_user_messages > 0 or totals.turns > 0 or totals.spawned_agents > 0
    if thresholds.max_elapsed_hours is not None and has_activity and window_started_at is not None:
        elapsed_hours = (
            _parse_utc(observed_at) - _parse_utc(window_started_at)
        ).total_seconds() / _SECONDS_PER_HOUR
        if elapsed_hours >= thresholds.max_elapsed_hours:
            matched.append(
                f"elapsed_hours: {elapsed_hours:.2f} >= {thresholds.max_elapsed_hours:.2f}"
            )
    return tuple(matched)


def _wake_prompt(manifest: BatchManifest, totals: ActivityTotals) -> str:
    host_summary = ", ".join(
        f"{host}: {count}" for host, count in sorted(manifest.counts_by_host.items())
    )
    reasons = "; ".join(manifest.triggered_by)
    lines = [
        f"Self-evolution batch `{manifest.batch_id}` is ready.",
        f"- Triggered by: {reasons}",
        f"- User messages: {manifest.message_count} ({host_summary or 'none'})",
        (
            f"- Activity totals: turns={totals.turns}, spawned_agents={totals.spawned_agents}, "
            f"failed_turns={totals.failed_turns}, cost_usd={totals.cost_usd:.2f}, "
            f"active_work_hours={totals.active_work_seconds / _SECONDS_PER_HOUR:.2f}"
        ),
    ]
    if manifest.earliest_received_at and manifest.latest_received_at:
        lines.append(
            f"- Message window: {manifest.earliest_received_at} .. {manifest.latest_received_at}"
        )
    if manifest.unavailable_hosts:
        lines.append(f"- Unavailable hosts (cursors held): {', '.join(manifest.unavailable_hosts)}")
    lines.extend(
        [
            f"- User messages: `{manifest.messages_path}` (mode 0600)",
            f"- Activity summary: `{manifest.activity_summary_path}` (mode 0600)",
            f"- Manifest: `$MEIVA_HOME/self_evolution/batches/{manifest.batch_id}/manifest.json`",
            "",
            "Load the `meiva-self-evolution` skill. When triggered by `user_messages`, read "
            "`user-messages.jsonl` directly (without keyword pre-filtering) and cross-check "
            "`activity-summary.json`. When triggered by non-message metrics with few user "
            "messages, start from `failed_turn_samples` and `top_agents` in "
            "`activity-summary.json` and inspect those agent timelines.",
        ]
    )
    return "\n".join(lines)


def plan_init_cursor(
    state: SelfEvolutionState, snapshot: FleetActivitySnapshot
) -> SelfEvolutionState:
    """Baseline reachable host cursors and window start without triggering a batch."""
    return SelfEvolutionState(
        host_cursors=advance_cursors(state.host_cursors, snapshot),
        window_started_at=snapshot.observed_at,
        last_batch_id=state.last_batch_id,
        rounds=state.rounds,
        messages_since_verification=state.messages_since_verification,
        turns_since_verification=state.turns_since_verification,
    )


def plan_round(
    config: SelfEvolutionConfig,
    state: SelfEvolutionState,
    snapshot: FleetActivitySnapshot,
    *,
    force: bool = False,
) -> RoundDecision:
    """Decide whether to wait silently or export a batch and wake the owner agent."""
    filtered = sorted(
        (row for row in snapshot.messages if is_real_user_message(row)),
        key=lambda row: (_parse_utc(row.received_at), row.host, row.agent, row.inbox_id),
    )
    counts = dict(sorted(Counter(row.host for row in filtered).items()))
    unavailable = sorted(set(snapshot.unavailable_hosts))
    has_activity = (
        len(filtered) > 0 or snapshot.totals.turns > 0 or snapshot.totals.spawned_agents > 0
    )
    matched = evaluate_thresholds(
        config.thresholds,
        filtered_user_messages=len(filtered),
        totals=snapshot.totals,
        observed_at=snapshot.observed_at,
        window_started_at=state.window_started_at,
    )

    should_trigger = (force and has_activity) or (not force and bool(matched))
    if not should_trigger:
        return WaitDecision(
            user_messages=len(filtered),
            turns=snapshot.totals.turns,
            spawned_agents=snapshot.totals.spawned_agents,
            cost_usd=snapshot.totals.cost_usd,
            active_work_hours=snapshot.totals.active_work_seconds / _SECONDS_PER_HOUR,
            counts_by_host=counts,
            unavailable_hosts=unavailable,
            initialize_window_to=snapshot.observed_at if state.window_started_at is None else None,
        )

    triggered_by = (*matched, "force") if force else matched
    next_round = state.rounds + 1
    batch_id = _format_batch_id(snapshot.observed_at, next_round)
    next_cursors = advance_cursors(state.host_cursors, snapshot)
    next_state = SelfEvolutionState(
        host_cursors=next_cursors,
        window_started_at=snapshot.observed_at,
        last_batch_id=batch_id,
        rounds=next_round,
        messages_since_verification=state.messages_since_verification + len(filtered),
        turns_since_verification=state.turns_since_verification + snapshot.totals.turns,
    )
    messages_path = f"$MEIVA_HOME/self_evolution/batches/{batch_id}/user-messages.jsonl"
    activity_summary_path = f"$MEIVA_HOME/self_evolution/batches/{batch_id}/activity-summary.json"
    peer_activity = summarize_peer_activity(
        snapshot.peer_activity, snapshot.host_watermarks, unavailable, state.host_cursors
    )
    excluded_agents = set(config.exclude_agents())
    inline_approvals = summarize_inline_approvals(
        (
            InlineApprovalPointer(
                host=row.host,
                agent=row.agent,
                alias=row.alias,
                label=row.label,
                inbox_id=row.inbox_id,
            ),
            row.text,
        )
        for row in filtered
        if row.kind == "user" and row.after_inline_question and row.agent not in excluded_agents
    )
    activity_summary = ActivitySummary(
        batch_id=batch_id,
        observed_at=snapshot.observed_at,
        triggered_by=triggered_by,
        thresholds=config.thresholds,
        totals=snapshot.totals,
        metrics_by_host=dict(sorted(snapshot.metrics_by_host.items())),
        top_agents=snapshot.top_agents,
        failed_turn_samples=snapshot.failed_turn_samples,
        peer_activity=peer_activity,
        question_answers=summarize_question_answers(
            row.text for row in filtered if row.kind == "question_answer"
        ),
        inline_approvals=inline_approvals,
        unavailable_hosts=unavailable,
    )
    manifest = BatchManifest(
        batch_id=batch_id,
        observed_at=snapshot.observed_at,
        round=next_round,
        triggered_by=triggered_by,
        message_count=len(filtered),
        counts_by_host=counts,
        earliest_received_at=filtered[0].received_at if filtered else None,
        latest_received_at=filtered[-1].received_at if filtered else None,
        messages_path=messages_path,
        activity_summary_path=activity_summary_path,
        unavailable_hosts=unavailable,
        host_watermarks=dict(sorted(snapshot.host_watermarks.items())),
        host_cursors_after=next_cursors,
        window_started_at_before=state.window_started_at,
        window_started_at_after=snapshot.observed_at,
        peer_activity=peer_activity.coverage,
    )
    return TriggerDecision(
        batch_id=batch_id,
        triggered_by=triggered_by,
        messages=tuple(filtered),
        activity_summary=activity_summary,
        manifest=manifest,
        next_state=next_state,
        wake_prompt=_wake_prompt(manifest, snapshot.totals),
    )
