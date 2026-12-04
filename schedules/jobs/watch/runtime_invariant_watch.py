# meiva:link schedules/README.md

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from psycopg import Connection

from base.daemon.schedules.inputs import ScheduleInputs
from base.host.boundary.json_values import is_object_dict, is_object_list
from schedules.jobs.telemetry_event import emit_system_event
from schedules.plans.watch.runtime_invariant_rule import (
    INVARIANT_ORDER,
    InvariantCode,
    MonitorState,
    RoundDecision,
    RoundObservation,
    StreamReading,
    StreamWatermark,
    Violation,
    ViolationRecord,
    apply_delivery_outcomes,
    evaluate_round,
    format_violation_message,
)

__all__ = [
    "ROUND_EVENT_NAME",
    "VIOLATION_EVENT_NAME",
    "EmitEvent",
    "SendMessage",
    "observe_invariants",
    "read_state",
    "run_round",
    "write_state",
]

ROUND_EVENT_NAME = "runtime_invariant_watch_round"
VIOLATION_EVENT_NAME = "runtime_invariant_violation"

SendMessage = Callable[[int, str], None]
EmitEvent = Callable[[str, Mapping[str, object]], None]

_QUERY_I4 = """
SELECT
    s.agent_id,
    a.status,
    a.status_changed_at,
    s.epoch,
    s.context_id,
    s.last_seq,
    opened.seq AS opened_seq,
    opened.turn_id
FROM agent_runtime_streams s
JOIN agents_meta a ON a.id = s.agent_id
CROSS JOIN LATERAL (
    SELECT e.seq, e.turn_id
    FROM agent_runtime_events e
    WHERE e.agent_id = s.agent_id
      AND e.context_id = s.context_id
      AND e.kind = 'turn_opened'
    ORDER BY e.seq DESC
    LIMIT 1
) opened
WHERE s.active
  AND a.status <> 'running'
  AND a.status_changed_at <= %s
  AND NOT EXISTS (
      SELECT 1
      FROM agent_runtime_events closed
      WHERE closed.agent_id = s.agent_id
        AND closed.context_id = s.context_id
        AND closed.turn_id = opened.turn_id
        AND closed.kind = 'turn_ended'
        AND closed.seq > opened.seq
  )
ORDER BY s.agent_id
"""

_QUERY_I6A = """
SELECT
    ef.agent_id,
    ef.effect_no,
    ef.business_key,
    ef.state,
    ef.delivery_mode,
    s.epoch,
    s.last_seq,
    EXISTS (
        SELECT 1
        FROM agent_publications p
        WHERE p.agent_id = ef.agent_id
          AND p.source_key = ef.business_key
          AND (p.runtime_source_key = ef.source_key OR p.content IS NOT NULL)
    ) AS has_publication
FROM agent_runtime_effects ef
JOIN agent_runtime_streams s ON s.agent_id = ef.agent_id
WHERE s.active
  AND ef.kind = 'publication'
  AND (
      ef.state <> 'acked'
      OR NOT EXISTS (
          SELECT 1
          FROM agent_publications p
          WHERE p.agent_id = ef.agent_id
            AND p.source_key = ef.business_key
            AND (p.runtime_source_key = ef.source_key OR p.content IS NOT NULL)
      )
  )
ORDER BY ef.agent_id, ef.effect_no
"""

_QUERY_STREAMS = """
SELECT
    s.agent_id,
    s.epoch,
    s.last_seq,
    a.status,
    a.last_active_at
FROM agent_runtime_streams s
JOIN agents_meta a ON a.id = s.agent_id
WHERE s.active
ORDER BY s.agent_id
"""

_QUERY_I7 = """
SELECT
    s.agent_id,
    s.epoch AS stream_epoch,
    h.seq AS latest_epoch,
    h.harness AS latest_harness,
    h.started_at AS epoch_started_at,
    a.status,
    a.last_active_at,
    a.last_admission_at
FROM agent_runtime_streams s
JOIN agents_meta a ON a.id = s.agent_id
JOIN agent_harness_epochs h
  ON h.agent_id = s.agent_id
 AND h.ended_at IS NULL
WHERE s.active
  AND s.epoch < h.seq
  AND (
      a.last_active_at >= h.started_at
      OR (a.last_admission_at >= h.started_at AND a.status <> 'running')
  )
ORDER BY s.agent_id
"""


def _iso(value: datetime | None) -> str:
    return "null" if value is None else value.isoformat()


def observe_invariants(
    conn: Connection,
    *,
    now: datetime,
    idle_grace_seconds: int,
) -> RoundObservation:
    grace_cutoff = now - timedelta(seconds=idle_grace_seconds)
    with conn.cursor() as cur:
        cur.execute(_QUERY_I4, (grace_cutoff,))
        i4 = tuple(
            Violation(
                invariant="I4",
                agent_id=int(agent_id),
                subject=f"turn:{turn_id}" if turn_id is not None else f"seq:{opened_seq}",
                evidence=(
                    f"status={status} status_changed_at={_iso(status_changed_at)} "
                    f"epoch={epoch} context_id={context_id} opened_seq={opened_seq} "
                    f"turn_id={turn_id} last_seq={last_seq}"
                ),
            )
            for (
                agent_id,
                status,
                status_changed_at,
                epoch,
                context_id,
                last_seq,
                opened_seq,
                turn_id,
            ) in cur.fetchall()
        )

        cur.execute(_QUERY_I6A)
        i6a = tuple(
            Violation(
                invariant="I6a",
                agent_id=int(agent_id),
                subject=f"effect:{effect_no}",
                evidence=(
                    f"effect_no={effect_no} business_key={business_key} state={state} "
                    f"has_publication={bool(has_publication)} mode={delivery_mode} "
                    f"epoch={epoch} last_seq={last_seq}"
                ),
            )
            for (
                agent_id,
                effect_no,
                business_key,
                state,
                delivery_mode,
                epoch,
                last_seq,
                has_publication,
            ) in cur.fetchall()
        )

        cur.execute(_QUERY_STREAMS)
        streams = tuple(
            StreamReading(
                agent_id=int(agent_id),
                epoch=int(epoch),
                last_seq=int(last_seq),
                status=str(status),
                last_active_at=last_active_at,
            )
            for (agent_id, epoch, last_seq, status, last_active_at) in cur.fetchall()
        )

        cur.execute(_QUERY_I7)
        i7 = tuple(
            Violation(
                invariant="I7",
                agent_id=int(agent_id),
                subject=f"epoch:{stream_epoch}<{latest_epoch}",
                evidence=(
                    f"stream_epoch={stream_epoch} latest_epoch={latest_epoch} "
                    f"harness={latest_harness} epoch_started_at={_iso(epoch_started_at)} "
                    f"status={status} last_active_at={_iso(last_active_at)} "
                    f"last_admission_at={_iso(last_admission_at)}"
                ),
            )
            for (
                agent_id,
                stream_epoch,
                latest_epoch,
                latest_harness,
                epoch_started_at,
                status,
                last_active_at,
                last_admission_at,
            ) in cur.fetchall()
        )

    return RoundObservation(i4=i4, i6a=i6a, i7=i7, streams=streams)


def _parse_datetime(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def _parse_invariant(raw: object) -> InvariantCode | None:
    match raw:
        case "I4":
            return "I4"
        case "I6a":
            return "I6a"
        case "I6b":
            return "I6b"
        case "I7":
            return "I7"
        case _:
            return None


def read_state(path: Path) -> MonitorState:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return MonitorState()
    if not is_object_dict(payload) or payload.get("version") != 1:
        return MonitorState()

    initialized = bool(payload.get("initialized", False))
    violations: dict[str, ViolationRecord] = {}
    raw_violations = payload.get("violations")
    if is_object_dict(raw_violations):
        for key, item in raw_violations.items():
            if not is_object_dict(item):
                continue
            invariant = _parse_invariant(item.get("invariant"))
            agent_id = item.get("agent_id")
            subject = item.get("subject")
            evidence = item.get("evidence")
            streak = item.get("streak")
            reported = item.get("reported")
            if (
                invariant is None
                or not isinstance(agent_id, int)
                or isinstance(agent_id, bool)
                or not isinstance(subject, str)
                or not isinstance(evidence, str)
                or not isinstance(streak, int)
                or isinstance(streak, bool)
                or not isinstance(reported, bool)
            ):
                continue
            raw_targets = item.get("notified_targets")
            notified_targets = (
                tuple(t for t in raw_targets if isinstance(t, int) and not isinstance(t, bool))
                if is_object_list(raw_targets)
                else ()
            )
            event_emitted = bool(item.get("event_emitted", reported))
            violations[key] = ViolationRecord(
                invariant=invariant,
                agent_id=agent_id,
                subject=subject,
                evidence=evidence,
                streak=streak,
                reported=reported,
                notified_targets=notified_targets,
                event_emitted=event_emitted,
            )

    watermarks: dict[int, StreamWatermark] = {}
    raw_watermarks = payload.get("watermarks")
    if is_object_dict(raw_watermarks):
        for key, item in raw_watermarks.items():
            if not is_object_dict(item):
                continue
            try:
                agent_id = int(key)
            except ValueError:
                continue
            last_seq = item.get("last_seq")
            active_at = _parse_datetime(item.get("baseline_active_at"))
            if not isinstance(last_seq, int) or isinstance(last_seq, bool) or active_at is None:
                continue
            watermarks[agent_id] = StreamWatermark(
                last_seq=last_seq,
                baseline_active_at=active_at,
            )

    return MonitorState(
        initialized=initialized,
        violations=violations,
        watermarks=watermarks,
    )


def write_state(path: Path, state: MonitorState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "initialized": state.initialized,
        "violations": {
            key: {
                "invariant": record.invariant,
                "agent_id": record.agent_id,
                "subject": record.subject,
                "evidence": record.evidence,
                "streak": record.streak,
                "reported": record.reported,
                "notified_targets": list(record.notified_targets),
                "event_emitted": record.event_emitted,
            }
            for key, record in sorted(state.violations.items())
        },
        "watermarks": {
            str(agent_id): {
                "last_seq": wm.last_seq,
                "baseline_active_at": wm.baseline_active_at.isoformat(),
            }
            for agent_id, wm in sorted(state.watermarks.items())
        },
    }
    text = json.dumps(payload, indent=2, sort_keys=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _default_emitter(inputs: ScheduleInputs, process: str) -> EmitEvent:
    def _emit(event_name: str, attributes: Mapping[str, object]) -> None:
        emit_system_event(
            event_name,
            attributes,
            process=process,
            producer=inputs.producer,
            machine_reader=inputs.machine.name,
            image=inputs.image,
            home=inputs.home,
        )

    return _emit


@dataclass
class _DeliverySummary:
    notes: list[str]
    notified: int = 0
    notify_failures: int = 0
    emit_failures: int = 0
    baseline_failed: bool = False
    failed_events: list[str] | None = None
    failed_targets: dict[str, list[int]] | None = None


def _deliver_round(
    decision: RoundDecision,
    *,
    lead_agent: int,
    send: SendMessage,
    emit: EmitEvent,
) -> _DeliverySummary:
    summary = _DeliverySummary(notes=[], failed_events=[], failed_targets={})
    assert summary.failed_events is not None and summary.failed_targets is not None
    if decision.baseline:
        if decision.baseline_summary is not None:
            try:
                send(lead_agent, decision.baseline_summary)
                summary.notified += 1
                summary.notes.append(f"baseline_summary->#{lead_agent}")
            except Exception as exc:
                summary.baseline_failed = True
                summary.notify_failures += 1
                summary.notes.append(
                    f"baseline_summary_failed=#{lead_agent}:{type(exc).__name__}:{exc}"
                )
        return summary

    for alert in decision.confirmed_new:
        v = alert.violation
        key = v.key()
        if alert.emit_event:
            try:
                emit(
                    VIOLATION_EVENT_NAME,
                    {
                        "agent_id": v.agent_id,
                        "invariant": v.invariant,
                        "subject": v.subject,
                        "evidence": v.evidence,
                        "streak": alert.streak,
                    },
                )
            except Exception as exc:
                summary.failed_events.append(key)
                summary.emit_failures += 1
                summary.notes.append(f"violation_emit_failed={key}:{type(exc).__name__}:{exc}")
        text = format_violation_message(alert)
        for target in alert.pending_targets:
            try:
                send(target, text)
                summary.notified += 1
            except Exception as exc:
                summary.failed_targets.setdefault(key, []).append(target)
                summary.notify_failures += 1
                summary.notes.append(f"notify_failed={key}->#{target}:{type(exc).__name__}:{exc}")
    return summary


def run_round(
    *,
    conn: Connection,
    state_path: Path,
    now: datetime,
    idle_grace_seconds: int,
    confirm_rounds: int,
    lead_agent: int,
    notify_agents: Sequence[int],
    send: SendMessage,
    emit: EmitEvent,
) -> str:
    state = read_state(state_path)
    observation = observe_invariants(conn, now=now, idle_grace_seconds=idle_grace_seconds)
    decision = evaluate_round(
        observation,
        state,
        confirm_rounds=confirm_rounds,
        notify_targets=notify_agents,
    )
    delivery = _deliver_round(decision, lead_agent=lead_agent, send=send, emit=emit)
    final_state = apply_delivery_outcomes(
        decision.next_state,
        baseline_failed=delivery.baseline_failed,
        failed_events=delivery.failed_events or (),
        failed_targets=delivery.failed_targets,
    )
    write_state(state_path, final_state)

    counts = dict.fromkeys(INVARIANT_ORDER, 0)
    for item in decision.all_observed:
        counts[item.invariant] += 1

    try:
        emit(
            ROUND_EVENT_NAME,
            {
                "rounds": 1,
                "baseline": decision.baseline,
                "checked_streams": len(observation.streams),
                "active_violations": len(decision.all_observed),
                "confirmed_new": len(decision.confirmed_new),
                "i4_count": counts["I4"],
                "i6a_count": counts["I6a"],
                "i6b_count": counts["I6b"],
                "i7_count": counts["I7"],
                "notified": delivery.notified,
                "notify_failures": delivery.notify_failures,
            },
        )
    except Exception as exc:
        delivery.emit_failures += 1
        delivery.notes.append(f"round_emit_failed={type(exc).__name__}:{exc}")

    parts = [
        f"round baseline={int(decision.baseline)}",
        f"streams={len(observation.streams)}",
        f"active={len(decision.all_observed)}",
        f"i4={counts['I4']}",
        f"i6a={counts['I6a']}",
        f"i6b={counts['I6b']}",
        f"i7={counts['I7']}",
        f"confirmed_new={len(decision.confirmed_new)}",
        f"recovered={len(decision.recovered_keys)}",
        f"notified={delivery.notified}",
    ]
    if delivery.notify_failures:
        parts.append(f"notify_failures={delivery.notify_failures}")
    if delivery.emit_failures:
        parts.append(f"emit_failures={delivery.emit_failures}")
    summary = " ".join(parts)
    return " | ".join([summary, *delivery.notes]) if delivery.notes else summary


def run_schedule_round(
    *,
    inputs: ScheduleInputs,
    state_path: Path,
    now: datetime,
    process: str,
    idle_grace_seconds: int,
    confirm_rounds: int,
    lead_agent: int,
    notify_agents: Sequence[int],
    send: SendMessage,
) -> str:
    with inputs.database().connect(autocommit=True) as conn:
        return run_round(
            conn=conn,
            state_path=state_path,
            now=now,
            idle_grace_seconds=idle_grace_seconds,
            confirm_rounds=confirm_rounds,
            lead_agent=lead_agent,
            notify_agents=notify_agents,
            send=send,
            emit=_default_emitter(inputs, process),
        )
