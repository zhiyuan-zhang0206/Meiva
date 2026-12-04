# meiva:link schedules/README.md

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

InvariantCode = Literal["I4", "I6a", "I6b", "I7"]

INVARIANT_ORDER: tuple[InvariantCode, ...] = ("I4", "I6a", "I6b", "I7")

_INVARIANT_TITLES: dict[InvariantCode, str] = {
    "I4": "non-running agent still has an unclosed turn_opened (no matching turn_ended)",
    "I6a": "publication effect is not acked or lacks a matching agent_publications row",
    "I6b": "agent completed a turn (last_active_at advanced) while stream last_seq did not move",
    "I7": "stream epoch lags behind latest harness epoch after a turn ran or was admitted",
}


@dataclass(frozen=True)
class Violation:
    invariant: InvariantCode
    agent_id: int
    subject: str
    evidence: str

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
    all_observed: tuple[Violation, ...]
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
) -> RoundDecision:
    if confirm_rounds < 1:
        raise ValueError("confirm_rounds must be at least 1")
    targets = tuple(dict.fromkeys(notify_targets))
    i6b, next_watermarks = detect_stream_stalls(observation.streams, state.watermarks)
    unique_observed: dict[str, Violation] = {}
    for item in (*observation.i4, *observation.i6a, *i6b, *observation.i7):
        unique_observed[item.key()] = item
    all_observed = tuple(sorted(unique_observed.values(), key=_sort_key))

    if not state.initialized:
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
            for item in all_observed
        }
        summary = (
            format_baseline_summary(all_observed, checked_streams=len(observation.streams))
            if all_observed
            else None
        )
        return RoundDecision(
            baseline=True,
            all_observed=all_observed,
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
    for item in all_observed:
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

    recovered = tuple(sorted(key for key in state.violations if key not in next_violations))
    return RoundDecision(
        baseline=False,
        all_observed=all_observed,
        baseline_summary=None,
        confirmed_new=tuple(confirmed_new),
        recovered_keys=recovered,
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


def format_violation_message(alert: ConfirmedAlert) -> str:
    v = alert.violation
    title = _INVARIANT_TITLES[v.invariant]
    return (
        f"[runtime-invariant-watch] Violated {v.invariant} (confirmed for {alert.streak} consecutive rounds)\n"
        f"- agent_id: #{v.agent_id}\n"
        f"- invariant: {v.invariant} - {title}\n"
        f"- subject: {v.subject}\n"
        f"- evidence: {v.evidence}"
    )


def format_baseline_summary(
    violations: Sequence[Violation],
    *,
    checked_streams: int,
) -> str:
    counts = dict.fromkeys(INVARIANT_ORDER, 0)
    grouped: dict[InvariantCode, list[Violation]] = {code: [] for code in INVARIANT_ORDER}
    for item in violations:
        counts[item.invariant] += 1
        grouped[item.invariant].append(item)
    summary_parts = ", ".join(f"{code}={counts[code]}" for code in INVARIANT_ORDER)
    lines = [
        f"[runtime-invariant-watch] Baseline summary (scanned {checked_streams} active streams, {len(violations)} pre-existing violations: {summary_parts})",
        "Pre-existing violations above are recorded as baseline and will not be alerted individually; recurrences after recovery or newly confirmed violations will alert #405 and #1818.",
    ]
    for code in INVARIANT_ORDER:
        items = grouped[code]
        if not items:
            continue
        lines.append(f"\n### {code} ({len(items)}) - {_INVARIANT_TITLES[code]}")
        for item in items:
            lines.append(f"- #{item.agent_id} [{item.subject}]: {item.evidence}")
    return "\n".join(lines)
