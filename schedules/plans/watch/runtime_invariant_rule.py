# meiva:link schedules/README.md

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

InvariantCode = Literal["I4", "I6a", "I6b", "I7"]
StateResetReason = Literal["missing", "corrupt"]

INVARIANT_ORDER: tuple[InvariantCode, ...] = ("I4", "I6a", "I6b", "I7")

_INVARIANT_TITLES: dict[InvariantCode, str] = {
    "I4": "non-running agent still has an unclosed turn_opened (no matching turn_ended)",
    "I6a": "publication effect is pending or terminal without an agent_publications row",
    "I6b": "agent completed a turn (last_active_at advanced) while stream last_seq did not move",
    "I7": "stream epoch lags behind latest harness epoch after a turn ran or was admitted",
}


@dataclass(frozen=True)
class Violation:
    invariant: InvariantCode
    agent_id: int
    subject: str
    evidence: str
    terminated: bool = False

    def key(self) -> str:
        return f"{self.invariant}:{self.agent_id}:{self.subject}"


@dataclass(frozen=True)
class StreamReading:
    agent_id: int
    epoch: int
    last_seq: int
    status: str
    last_active_at: datetime


@dataclass(frozen=True)
class StreamWatermark:
    last_seq: int
    baseline_active_at: datetime
    settled: bool = True


@dataclass(frozen=True)
class ViolationRecord:
    invariant: InvariantCode
    agent_id: int
    subject: str
    evidence: str
    streak: int
    reported: bool
    notified_targets: tuple[int, ...] = ()
    event_emitted: bool = False


@dataclass(frozen=True)
class MonitorState:
    initialized: bool = False
    violations: dict[str, ViolationRecord] = field(default_factory=dict)
    watermarks: dict[int, StreamWatermark] = field(default_factory=dict)


@dataclass(frozen=True)
class RoundObservation:
    i4: tuple[Violation, ...] = ()
    i4_suspended_keys: frozenset[str] = frozenset()
    i6a: tuple[Violation, ...] = ()
    i7: tuple[Violation, ...] = ()
    streams: tuple[StreamReading, ...] = ()


@dataclass(frozen=True)
class ConfirmedAlert:
    violation: Violation
    streak: int
    emit_event: bool
    pending_targets: tuple[int, ...]


@dataclass(frozen=True)
class RoundDecision:
    baseline: bool
    state_reset_reason: StateResetReason | None
    live_observed: tuple[Violation, ...]
    terminated_observed: tuple[Violation, ...]
    baseline_summary: str | None
    confirmed_new: tuple[ConfirmedAlert, ...]
    recovered_keys: tuple[str, ...]
    next_state: MonitorState


def detect_stream_stalls(
    streams: Sequence[StreamReading],
    previous: Mapping[int, StreamWatermark],
) -> tuple[tuple[Violation, ...], dict[int, StreamWatermark]]:
    stalls: list[Violation] = []
    next_watermarks: dict[int, StreamWatermark] = {}
    for reading in sorted(streams, key=lambda item: item.agent_id):
        prior = previous.get(reading.agent_id)
        if prior is None or reading.last_seq != prior.last_seq:
            next_watermarks[reading.agent_id] = StreamWatermark(
                last_seq=reading.last_seq,
                baseline_active_at=reading.last_active_at,
                settled=False,
            )
            continue
        if not prior.settled:
            next_watermarks[reading.agent_id] = StreamWatermark(
                last_seq=reading.last_seq,
                baseline_active_at=max(prior.baseline_active_at, reading.last_active_at),
                settled=True,
            )
            continue
        if reading.last_active_at > prior.baseline_active_at:
            stalls.append(
                Violation(
                    invariant="I6b",
                    agent_id=reading.agent_id,
                    subject=f"seq:{reading.last_seq}",
                    evidence=(
                        f"last_seq={reading.last_seq} unchanged while last_active_at advanced "
                        f"{prior.baseline_active_at.isoformat()} -> {reading.last_active_at.isoformat()} "
                        f"(epoch={reading.epoch}, status={reading.status})"
                    ),
                    terminated=reading.status == "terminated",
                )
            )
        next_watermarks[reading.agent_id] = prior
    return tuple(stalls), next_watermarks


def _sort_key(violation: Violation) -> tuple[int, int, str]:
    return (INVARIANT_ORDER.index(violation.invariant), violation.agent_id, violation.subject)


def evaluate_round(
    observation: RoundObservation,
    state: MonitorState,
    *,
    confirm_rounds: int,
    notify_targets: Sequence[int],
    state_reset_reason: StateResetReason | None = None,
    max_alerts_per_message: int = 20,
) -> RoundDecision:
    if confirm_rounds < 1:
        raise ValueError("confirm_rounds must be at least 1")
    if max_alerts_per_message < 1:
        raise ValueError("max_alerts_per_message must be at least 1")
    targets = tuple(dict.fromkeys(notify_targets))
    i6b, next_watermarks = detect_stream_stalls(observation.streams, state.watermarks)

    unique_observed: dict[str, Violation] = {}
    for item in (*observation.i4, *observation.i6a, *i6b, *observation.i7):
        unique_observed[item.key()] = item
    sorted_all = tuple(sorted(unique_observed.values(), key=_sort_key))
    live_observed = tuple(item for item in sorted_all if not item.terminated)
    terminated_observed = tuple(item for item in sorted_all if item.terminated)

    if not state.initialized:
        reason: StateResetReason = state_reset_reason or "missing"
        baseline_records = {
            item.key(): ViolationRecord(
                invariant=item.invariant,
                agent_id=item.agent_id,
                subject=item.subject,
                evidence=item.evidence,
                streak=confirm_rounds,
                reported=True,
                notified_targets=targets,
                event_emitted=True,
            )
            for item in live_observed
        }
        summary = format_baseline_summary(
            live_observed,
            checked_streams=len(observation.streams),
            terminated_count=len(terminated_observed),
            reason=reason,
            max_items=max_alerts_per_message,
        )
        return RoundDecision(
            baseline=True,
            state_reset_reason=reason,
            live_observed=live_observed,
            terminated_observed=terminated_observed,
            baseline_summary=summary,
            confirmed_new=(),
            recovered_keys=(),
            next_state=MonitorState(
                initialized=True,
                violations=baseline_records,
                watermarks=next_watermarks,
            ),
        )

    next_violations: dict[str, ViolationRecord] = {}
    confirmed_new: list[ConfirmedAlert] = []
    for item in live_observed:
        key = item.key()
        prior = state.violations.get(key)
        streak = 1 if prior is None else prior.streak + 1
        already_notified = () if prior is None else prior.notified_targets
        event_emitted = False if prior is None else prior.event_emitted
        was_reported = False if prior is None else prior.reported
        if not was_reported and streak >= confirm_rounds:
            pending_targets = tuple(t for t in targets if t not in already_notified)
            need_event = not event_emitted
            if pending_targets or need_event:
                confirmed_new.append(
                    ConfirmedAlert(
                        violation=item,
                        streak=streak,
                        emit_event=need_event,
                        pending_targets=pending_targets,
                    )
                )
            next_violations[key] = ViolationRecord(
                invariant=item.invariant,
                agent_id=item.agent_id,
                subject=item.subject,
                evidence=item.evidence,
                streak=streak,
                reported=True,
                notified_targets=targets,
                event_emitted=True,
            )
        else:
            next_violations[key] = ViolationRecord(
                invariant=item.invariant,
                agent_id=item.agent_id,
                subject=item.subject,
                evidence=item.evidence,
                streak=streak,
                reported=was_reported,
                notified_targets=already_notified,
                event_emitted=event_emitted,
            )

    recovered: list[str] = []
    for key, prior in state.violations.items():
        if key in next_violations:
            continue
        if key in observation.i4_suspended_keys and prior.reported:
            next_violations[key] = prior
            continue
        recovered.append(key)

    return RoundDecision(
        baseline=False,
        state_reset_reason=None,
        live_observed=live_observed,
        terminated_observed=terminated_observed,
        baseline_summary=None,
        confirmed_new=tuple(confirmed_new),
        recovered_keys=tuple(sorted(recovered)),
        next_state=MonitorState(
            initialized=True,
            violations=next_violations,
            watermarks=next_watermarks,
        ),
    )


def apply_delivery_outcomes(
    state: MonitorState,
    *,
    baseline_failed: bool = False,
    failed_events: Sequence[str] = (),
    failed_targets: Mapping[str, Sequence[int]] | None = None,
) -> MonitorState:
    if baseline_failed:
        return MonitorState(
            initialized=False,
            violations={},
            watermarks=dict(state.watermarks),
        )
    failed_event_set = set(failed_events)
    failed_target_map = failed_targets or {}
    if not failed_event_set and not failed_target_map:
        return state
    updated: dict[str, ViolationRecord] = {}
    for key, record in state.violations.items():
        dropped = set(failed_target_map.get(key, ()))
        event_failed = key in failed_event_set
        if not dropped and not event_failed:
            updated[key] = record
            continue
        remaining_notified = tuple(t for t in record.notified_targets if t not in dropped)
        updated[key] = ViolationRecord(
            invariant=record.invariant,
            agent_id=record.agent_id,
            subject=record.subject,
            evidence=record.evidence,
            streak=record.streak,
            reported=False,
            notified_targets=remaining_notified,
            event_emitted=record.event_emitted and not event_failed,
        )
    return MonitorState(
        initialized=state.initialized,
        violations=updated,
        watermarks=dict(state.watermarks),
    )


def format_batch_violation_message(
    alerts: Sequence[ConfirmedAlert],
    *,
    max_items: int,
) -> str:
    if not alerts:
        raise ValueError("alerts must be non-empty")
    counts = dict.fromkeys(INVARIANT_ORDER, 0)
    for alert in alerts:
        counts[alert.violation.invariant] += 1
    breakdown = ", ".join(f"{code}={counts[code]}" for code in INVARIANT_ORDER if counts[code])
    lines = [
        f"[runtime-invariant-watch] {len(alerts)} newly confirmed Runtime Protocol violation(s) ({breakdown})"
    ]
    shown = alerts[:max_items]
    for alert in shown:
        v = alert.violation
        lines.append(
            f"- {v.invariant} agent #{v.agent_id} [{v.subject}] (streak={alert.streak}): "
            f"{_INVARIANT_TITLES[v.invariant]} | {v.evidence}"
        )
    remaining = len(alerts) - len(shown)
    if remaining > 0:
        lines.append(
            f"... and {remaining} more violation(s) omitted (inspect runtime_invariant_violation events in Loki)."
        )
    return "\n".join(lines)


def format_baseline_summary(
    violations: Sequence[Violation],
    *,
    checked_streams: int,
    terminated_count: int,
    reason: StateResetReason,
    max_items: int,
) -> str:
    counts = dict.fromkeys(INVARIANT_ORDER, 0)
    for item in violations:
        counts[item.invariant] += 1
    summary_parts = ", ".join(f"{code}={counts[code]}" for code in INVARIANT_ORDER)
    action = (
        "State file corrupted - rebuilt baseline"
        if reason == "corrupt"
        else "State file missing - initialized baseline"
    )
    lines = [
        f"[runtime-invariant-watch] {action} (scanned {checked_streams} active streams, "
        f"{len(violations)} live pre-existing violations: {summary_parts}; "
        f"terminated_violations={terminated_count})",
        "Pre-existing live violations are recorded as baseline and will not be alerted individually; "
        "recurrences after recovery or newly confirmed violations will alert lead and ops agents.",
    ]
    shown = violations[:max_items]
    for item in shown:
        lines.append(f"- {item.invariant} agent #{item.agent_id} [{item.subject}]: {item.evidence}")
    remaining = len(violations) - len(shown)
    if remaining > 0:
        lines.append(f"... and {remaining} more pre-existing violation(s) omitted.")
    return "\n".join(lines)
