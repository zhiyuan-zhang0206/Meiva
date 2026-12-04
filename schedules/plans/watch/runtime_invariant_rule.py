# meiva:link schedules/README.md

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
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
class StateReset:
    reason: StateResetReason
    at: datetime


@dataclass(frozen=True)
class ViolationRecord:
    invariant: InvariantCode
    agent_id: int
    subject: str
    evidence: str
    streak: int
    notified_targets: tuple[int, ...] = ()
    delivery_attempts: dict[int, int] = field(default_factory=dict)
    event_emitted: bool = False


@dataclass(frozen=True)
class MonitorState:
    violations: dict[str, ViolationRecord] = field(default_factory=dict)
    watermarks: dict[int, StreamWatermark] = field(default_factory=dict)
    pending_reset_notice_targets: tuple[int, ...] = ()
    reset_notice: StateReset | None = None

    def with_attempt_started(self, keys: Sequence[str], target: int) -> MonitorState:
        key_set = set(keys)
        updated: dict[str, ViolationRecord] = {}
        for key, record in self.violations.items():
            if key not in key_set:
                updated[key] = record
                continue
            attempts = dict(record.delivery_attempts)
            attempts[target] = attempts.get(target, 0) + 1
            updated[key] = replace(record, delivery_attempts=attempts)
        return replace(self, violations=updated)

    def with_target_delivered(self, keys: Sequence[str], target: int) -> MonitorState:
        key_set = set(keys)
        updated: dict[str, ViolationRecord] = {}
        for key, record in self.violations.items():
            if key not in key_set or target in record.notified_targets:
                updated[key] = record
                continue
            updated[key] = replace(record, notified_targets=(*record.notified_targets, target))
        remaining_notice = tuple(t for t in self.pending_reset_notice_targets if t != target)
        notice = self.reset_notice if remaining_notice else None
        return replace(
            self,
            violations=updated,
            pending_reset_notice_targets=remaining_notice,
            reset_notice=notice,
        )

    def with_event_emitted(self, key: str) -> MonitorState:
        record = self.violations.get(key)
        if record is None or record.event_emitted:
            return self
        updated = dict(self.violations)
        updated[key] = replace(record, event_emitted=True)
        return replace(self, violations=updated)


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
class ExhaustedDelivery:
    violation: Violation
    target: int
    attempts: int


@dataclass(frozen=True)
class RoundDecision:
    state_reset: StateReset | None
    live_observed: tuple[Violation, ...]
    terminated_observed: tuple[Violation, ...]
    confirmed_counts: dict[InvariantCode, int]
    confirmed_alerts: tuple[ConfirmedAlert, ...]
    exhausted_deliveries: tuple[ExhaustedDelivery, ...]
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
    max_delivery_attempts: int = 5,
    state_reset: StateReset | None = None,
) -> RoundDecision:
    if confirm_rounds < 1:
        raise ValueError("confirm_rounds must be at least 1")
    if max_delivery_attempts < 1:
        raise ValueError("max_delivery_attempts must be at least 1")
    targets = tuple(dict.fromkeys(notify_targets))
    i6b, next_watermarks = detect_stream_stalls(observation.streams, state.watermarks)

    unique_observed: dict[str, Violation] = {}
    for item in (*observation.i4, *observation.i6a, *i6b, *observation.i7):
        unique_observed[item.key()] = item
    sorted_all = tuple(sorted(unique_observed.values(), key=_sort_key))
    live_observed = tuple(item for item in sorted_all if not item.terminated)
    terminated_observed = tuple(item for item in sorted_all if item.terminated)

    next_violations: dict[str, ViolationRecord] = {}
    confirmed_alerts: list[ConfirmedAlert] = []
    exhausted_deliveries: list[ExhaustedDelivery] = []

    for item in live_observed:
        key = item.key()
        prior = state.violations.get(key)
        streak = 1 if prior is None else prior.streak + 1
        notified = () if prior is None else prior.notified_targets
        attempts = {} if prior is None else dict(prior.delivery_attempts)
        event_emitted = False if prior is None else prior.event_emitted

        if streak >= confirm_rounds:
            pending_targets: list[int] = []
            for target in targets:
                if target in notified:
                    continue
                used = attempts.get(target, 0)
                if used == max_delivery_attempts:
                    exhausted_deliveries.append(
                        ExhaustedDelivery(violation=item, target=target, attempts=used)
                    )
                pending_targets.append(target)
            need_event = not event_emitted
            if pending_targets or need_event:
                confirmed_alerts.append(
                    ConfirmedAlert(
                        violation=item,
                        streak=streak,
                        emit_event=need_event,
                        pending_targets=tuple(pending_targets),
                    )
                )

        next_violations[key] = ViolationRecord(
            invariant=item.invariant,
            agent_id=item.agent_id,
            subject=item.subject,
            evidence=item.evidence,
            streak=streak,
            notified_targets=notified,
            delivery_attempts=attempts,
            event_emitted=event_emitted,
        )

    recovered: list[str] = []
    for key, prior in state.violations.items():
        if key in next_violations:
            continue
        if key in observation.i4_suspended_keys:
            next_violations[key] = prior
            continue
        recovered.append(key)

    confirmed_counts = dict.fromkeys(INVARIANT_ORDER, 0)
    for record in next_violations.values():
        if record.streak >= confirm_rounds:
            confirmed_counts[record.invariant] += 1

    reset_targets = targets if state_reset is not None else state.pending_reset_notice_targets
    reset_notice = state_reset if state_reset is not None else state.reset_notice
    return RoundDecision(
        state_reset=state_reset,
        live_observed=live_observed,
        terminated_observed=terminated_observed,
        confirmed_counts=confirmed_counts,
        confirmed_alerts=tuple(confirmed_alerts),
        exhausted_deliveries=tuple(exhausted_deliveries),
        recovered_keys=tuple(sorted(recovered)),
        next_state=MonitorState(
            violations=next_violations,
            watermarks=next_watermarks,
            pending_reset_notice_targets=reset_targets,
            reset_notice=reset_notice,
        ),
    )


def format_batch_violation_message(
    alerts: Sequence[ConfirmedAlert],
    *,
    max_per_invariant: int,
    reset_notice: StateReset | None = None,
) -> str:
    if not alerts:
        raise ValueError("alerts must be non-empty")
    grouped: dict[InvariantCode, list[ConfirmedAlert]] = {code: [] for code in INVARIANT_ORDER}
    for alert in alerts:
        grouped[alert.violation.invariant].append(alert)
    breakdown = ", ".join(
        f"{code}={len(grouped[code])}" for code in INVARIANT_ORDER if grouped[code]
    )
    lines = [
        f"[runtime-invariant-watch] {len(alerts)} confirmed Runtime Protocol violation(s) ({breakdown})"
    ]
    if reset_notice is not None:
        stamp = reset_notice.at.isoformat()
        if reset_notice.reason == "corrupt":
            lines.append(
                f"WARNING: state file was corrupted and reset at {stamp}; items below may repeat previously reported violations."
            )
        else:
            lines.append(
                f"NOTE: state file was missing and initialized at {stamp}; items below may repeat previously reported violations."
            )
    for code in INVARIANT_ORDER:
        section = grouped[code]
        if not section:
            continue
        lines.append(f"\n### {code} ({len(section)} total) - {_INVARIANT_TITLES[code]}")
        shown = section[:max_per_invariant]
        for alert in shown:
            v = alert.violation
            lines.append(
                f"- agent #{v.agent_id} [{v.subject}] (streak={alert.streak}): {v.evidence}"
            )
        remaining = len(section) - len(shown)
        if remaining > 0:
            lines.append(
                f"... and {remaining} more {code} violation(s) omitted (inspect runtime_invariant_violation in Loki)."
            )
    return "\n".join(lines)
