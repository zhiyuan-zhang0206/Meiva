from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import psycopg

from schedules.jobs.watch.runtime_invariant_watch import (
    ROUND_EVENT_NAME,
    VIOLATION_EVENT_NAME,
    observe_invariants,
    read_state,
    run_round,
    write_state,
)
from schedules.plans.watch.runtime_invariant_rule import (
    MonitorState,
    StreamWatermark,
    ViolationRecord,
)

_T0 = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)


def _digest(label: str) -> bytes:
    return hashlib.sha256(label.encode("utf-8")).digest()


def _create_agent(
    conn: psycopg.Connection,
    *,
    status: str = "idling",
    status_changed_at: datetime = _T0 - timedelta(minutes=10),
    last_active_at: datetime = _T0 - timedelta(minutes=10),
    last_admission_at: datetime | None = None,
    harness: str = "meiva",
) -> int:
    with conn.cursor() as cur:
        cur.execute("INSERT INTO agents DEFAULT VALUES RETURNING id")
        row = cur.fetchone()
        assert row is not None
        agent_id = int(row[0])
        cur.execute(
            """
            INSERT INTO agents_meta (
                id, status, harness, last_active_at, last_admission_at
            ) VALUES (%s, %s, %s, %s, %s)
            """,
            (agent_id, status, harness, last_active_at, last_admission_at),
        )
        cur.execute(
            "UPDATE agents_meta SET status_changed_at = %s WHERE id = %s",
            (status_changed_at, agent_id),
        )
    conn.commit()
    return agent_id


def _add_epoch(
    conn: psycopg.Connection,
    agent_id: int,
    *,
    seq: int,
    harness: str = "meiva",
    started_at: datetime = _T0 - timedelta(hours=1),
    ended_at: datetime | None = None,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO agent_harness_epochs (
                agent_id, seq, harness, started_at, ended_at, switched_by
            ) VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (agent_id, seq, harness, started_at, ended_at, "birth" if seq == 0 else "user"),
        )
    conn.commit()


def _add_stream(
    conn: psycopg.Connection,
    agent_id: int,
    *,
    epoch: int = 0,
    context_id: UUID | None = None,
    last_seq: int = 0,
    active: bool = True,
) -> UUID:
    ctx = context_id or uuid4()
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO agent_runtime_streams (
                agent_id, last_seq, retention_floor, active, epoch, context_id
            ) VALUES (%s, %s, 0, %s, %s, %s)
            """,
            (agent_id, last_seq, active, epoch, ctx),
        )
    conn.commit()
    return ctx


def _add_event(
    conn: psycopg.Connection,
    agent_id: int,
    *,
    seq: int,
    epoch: int,
    context_id: UUID,
    kind: str,
    turn_id: UUID | None = None,
    source_label: str | None = None,
    provenance: str = "host",
    checkpoint_id: str | None = None,
) -> bytes:
    src = _digest(source_label or f"{agent_id}:{seq}:{kind}:{uuid4()}")
    sem = _digest(f"sem:{agent_id}:{seq}")
    with conn.cursor() as cur:
        if checkpoint_id is not None:
            cur.execute(
                """
                INSERT INTO agent_runtime_events (
                    agent_id, seq, epoch, context_id, kind, source_key, semantic_digest,
                    turn_id, provenance, visible, quote_eligible, checkpoint_id,
                    start_pos, end_pos, block_pos, anchor_digest
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, true, false, %s, 0, 1, 0, %s)
                """,
                (
                    agent_id,
                    seq,
                    epoch,
                    context_id,
                    kind,
                    src,
                    sem,
                    turn_id,
                    provenance,
                    checkpoint_id,
                    sem,
                ),
            )
        else:
            cur.execute(
                """
                INSERT INTO agent_runtime_events (
                    agent_id, seq, epoch, context_id, kind, source_key, semantic_digest,
                    turn_id, provenance, visible, quote_eligible
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, true, false)
                """,
                (agent_id, seq, epoch, context_id, kind, src, sem, turn_id, provenance),
            )
        cur.execute(
            "UPDATE agent_runtime_streams SET last_seq = GREATEST(last_seq, %s) WHERE agent_id = %s",
            (seq, agent_id),
        )
    conn.commit()
    return src


def _add_effect(
    conn: psycopg.Connection,
    agent_id: int,
    *,
    kind: str,
    effect_no: int,
    business_key: str,
    state: str,
    source_key: bytes | None = None,
    delivery_mode: str | None = "prefix",
) -> None:
    receipt_ref = uuid4() if kind == "usage" else None
    mode = None if kind == "usage" else delivery_mode
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO agent_runtime_effect_cursors (agent_id, kind, last_no, contiguous_acked)
            VALUES (%s, %s, %s, 0)
            ON CONFLICT (agent_id, kind) DO UPDATE
            SET last_no = GREATEST(agent_runtime_effect_cursors.last_no, EXCLUDED.last_no)
            """,
            (agent_id, kind, effect_no),
        )
        cur.execute(
            """
            INSERT INTO agent_runtime_effects (
                agent_id, kind, effect_no, business_key, source_key, receipt_ref,
                receipt_digest, delivery_mode, state
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                agent_id,
                kind,
                effect_no,
                business_key,
                source_key,
                receipt_ref,
                _digest(f"rcpt:{business_key}"),
                mode,
                state,
            ),
        )
    conn.commit()


def _add_publication(
    conn: psycopg.Connection,
    agent_id: int,
    *,
    business_key: str,
    runtime_source_key: bytes,
    mode: str = "prefix",
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO agent_publications (
                agent_id, source_key, runtime_source_key, mode, suggestions, created_at
            ) VALUES (%s, %s, %s, %s, '[]'::jsonb, %s)
            """,
            (agent_id, business_key, runtime_source_key, mode, _T0),
        )
    conn.commit()


def test_i4_detects_unclosed_and_mismatched_turn_ended_on_non_running_agents(
    db_conn: psycopg.Connection,
) -> None:
    bad_open = _create_agent(
        db_conn, status="idling", status_changed_at=_T0 - timedelta(seconds=60)
    )
    _add_epoch(db_conn, bad_open, seq=0)
    ctx_open = _add_stream(db_conn, bad_open, epoch=0)
    open_turn = uuid4()
    _add_event(
        db_conn,
        bad_open,
        seq=1,
        epoch=0,
        context_id=ctx_open,
        kind="turn_opened",
        turn_id=open_turn,
    )

    bad_mismatch = _create_agent(
        db_conn, status="idling", status_changed_at=_T0 - timedelta(seconds=90)
    )
    _add_epoch(db_conn, bad_mismatch, seq=0)
    ctx_mis = _add_stream(db_conn, bad_mismatch, epoch=0)
    opened_id = uuid4()
    wrong_id = uuid4()
    _add_event(
        db_conn,
        bad_mismatch,
        seq=1,
        epoch=0,
        context_id=ctx_mis,
        kind="turn_opened",
        turn_id=opened_id,
    )
    _add_event(
        db_conn,
        bad_mismatch,
        seq=2,
        epoch=0,
        context_id=ctx_mis,
        kind="turn_ended",
        turn_id=wrong_id,
    )

    ok_running = _create_agent(
        db_conn, status="running", status_changed_at=_T0 - timedelta(minutes=5)
    )
    _add_epoch(db_conn, ok_running, seq=0)
    ctx_run = _add_stream(db_conn, ok_running, epoch=0)
    _add_event(
        db_conn, ok_running, seq=1, epoch=0, context_id=ctx_run, kind="turn_opened", turn_id=uuid4()
    )

    ok_grace = _create_agent(
        db_conn, status="idling", status_changed_at=_T0 - timedelta(seconds=10)
    )
    _add_epoch(db_conn, ok_grace, seq=0)
    ctx_grace = _add_stream(db_conn, ok_grace, epoch=0)
    _add_event(
        db_conn, ok_grace, seq=1, epoch=0, context_id=ctx_grace, kind="turn_opened", turn_id=uuid4()
    )

    ok_closed = _create_agent(
        db_conn, status="idling", status_changed_at=_T0 - timedelta(minutes=5)
    )
    _add_epoch(db_conn, ok_closed, seq=0)
    ctx_closed = _add_stream(db_conn, ok_closed, epoch=0)
    closed_turn = uuid4()
    _add_event(
        db_conn,
        ok_closed,
        seq=1,
        epoch=0,
        context_id=ctx_closed,
        kind="turn_opened",
        turn_id=closed_turn,
    )
    _add_event(
        db_conn,
        ok_closed,
        seq=2,
        epoch=0,
        context_id=ctx_closed,
        kind="turn_ended",
        turn_id=closed_turn,
    )

    ok_inactive = _create_agent(
        db_conn, status="idling", status_changed_at=_T0 - timedelta(minutes=5)
    )
    _add_epoch(db_conn, ok_inactive, seq=0)
    ctx_inact = _add_stream(db_conn, ok_inactive, epoch=0, active=False)
    _add_event(
        db_conn,
        ok_inactive,
        seq=1,
        epoch=0,
        context_id=ctx_inact,
        kind="turn_opened",
        turn_id=uuid4(),
    )

    obs = observe_invariants(db_conn, now=_T0, idle_grace_seconds=30)

    assert [(v.agent_id, v.invariant, v.subject) for v in obs.i4] == [
        (bad_open, "I4", f"turn:{open_turn}"),
        (bad_mismatch, "I4", f"turn:{opened_id}"),
    ]


def test_i6a_detects_unsettled_or_missing_publications_and_ignores_healthy_ones(
    db_conn: psycopg.Connection,
) -> None:
    bad_pending = _create_agent(db_conn)
    _add_epoch(db_conn, bad_pending, seq=0)
    ctx_p = _add_stream(db_conn, bad_pending, epoch=0)
    src_p = _add_event(
        db_conn,
        bad_pending,
        seq=1,
        epoch=0,
        context_id=ctx_p,
        kind="reply",
        provenance="native",
        checkpoint_id="ckpt-1",
    )
    _add_effect(
        db_conn,
        bad_pending,
        kind="publication",
        effect_no=1,
        business_key="reply:pending",
        state="pending",
        source_key=src_p,
    )

    bad_missing_ev = _create_agent(db_conn)
    _add_epoch(db_conn, bad_missing_ev, seq=0)
    ctx_m = _add_stream(db_conn, bad_missing_ev, epoch=0)
    src_m = _add_event(
        db_conn,
        bad_missing_ev,
        seq=1,
        epoch=0,
        context_id=ctx_m,
        kind="reply",
        provenance="native",
        checkpoint_id="ckpt-2",
    )
    _add_effect(
        db_conn,
        bad_missing_ev,
        kind="publication",
        effect_no=1,
        business_key="reply:missing-ev",
        state="missing_evidence",
        source_key=src_m,
    )

    bad_no_pub = _create_agent(db_conn)
    _add_epoch(db_conn, bad_no_pub, seq=0)
    ctx_np = _add_stream(db_conn, bad_no_pub, epoch=0)
    src_np = _add_event(
        db_conn,
        bad_no_pub,
        seq=1,
        epoch=0,
        context_id=ctx_np,
        kind="reply",
        provenance="native",
        checkpoint_id="ckpt-3",
    )
    _add_effect(
        db_conn,
        bad_no_pub,
        kind="publication",
        effect_no=1,
        business_key="reply:acked-no-pub",
        state="acked",
        source_key=src_np,
    )

    ok_acked = _create_agent(db_conn)
    _add_epoch(db_conn, ok_acked, seq=0)
    ctx_ok = _add_stream(db_conn, ok_acked, epoch=0)
    src_ok = _add_event(
        db_conn,
        ok_acked,
        seq=1,
        epoch=0,
        context_id=ctx_ok,
        kind="reply",
        provenance="native",
        checkpoint_id="ckpt-4",
    )
    _add_effect(
        db_conn,
        ok_acked,
        kind="publication",
        effect_no=1,
        business_key="reply:ok",
        state="acked",
        source_key=src_ok,
    )
    _add_publication(db_conn, ok_acked, business_key="reply:ok", runtime_source_key=src_ok)

    ok_usage = _create_agent(db_conn)
    _add_epoch(db_conn, ok_usage, seq=0)
    _add_stream(db_conn, ok_usage, epoch=0)
    _add_effect(
        db_conn,
        ok_usage,
        kind="usage",
        effect_no=1,
        business_key="usage:1",
        state="pending",
        source_key=None,
    )

    obs = observe_invariants(db_conn, now=_T0, idle_grace_seconds=30)

    assert [(v.agent_id, v.invariant, v.subject) for v in obs.i6a] == [
        (bad_pending, "I6a", "effect:1"),
        (bad_missing_ev, "I6a", "effect:1"),
        (bad_no_pub, "I6a", "effect:1"),
    ]
    assert "has_publication=False" in obs.i6a[2].evidence


def test_i7_detects_lagging_stream_epoch_after_completed_or_admitted_turn(
    db_conn: psycopg.Connection,
) -> None:
    switched_at = _T0 - timedelta(minutes=15)

    bad_active = _create_agent(
        db_conn, status="idling", harness="codex", last_active_at=_T0 - timedelta(minutes=5)
    )
    _add_epoch(
        db_conn,
        bad_active,
        seq=0,
        harness="meiva",
        started_at=_T0 - timedelta(hours=2),
        ended_at=switched_at,
    )
    _add_epoch(db_conn, bad_active, seq=1, harness="codex", started_at=switched_at, ended_at=None)
    _add_stream(db_conn, bad_active, epoch=0, last_seq=5)

    bad_admitted = _create_agent(
        db_conn,
        status="idling",
        harness="claude_code",
        last_active_at=_T0 - timedelta(hours=1),
        last_admission_at=_T0 - timedelta(minutes=3),
    )
    _add_epoch(
        db_conn,
        bad_admitted,
        seq=0,
        harness="meiva",
        started_at=_T0 - timedelta(hours=2),
        ended_at=switched_at,
    )
    _add_epoch(
        db_conn, bad_admitted, seq=1, harness="claude_code", started_at=switched_at, ended_at=None
    )
    _add_stream(db_conn, bad_admitted, epoch=0, last_seq=5)

    ok_caught_up = _create_agent(
        db_conn, status="idling", harness="codex", last_active_at=_T0 - timedelta(minutes=5)
    )
    _add_epoch(
        db_conn,
        ok_caught_up,
        seq=0,
        harness="meiva",
        started_at=_T0 - timedelta(hours=2),
        ended_at=switched_at,
    )
    _add_epoch(db_conn, ok_caught_up, seq=1, harness="codex", started_at=switched_at, ended_at=None)
    _add_stream(db_conn, ok_caught_up, epoch=1, last_seq=6)

    ok_no_turn = _create_agent(
        db_conn,
        status="idling",
        harness="codex",
        last_active_at=_T0 - timedelta(hours=1),
        last_admission_at=_T0 - timedelta(hours=1),
    )
    _add_epoch(
        db_conn,
        ok_no_turn,
        seq=0,
        harness="meiva",
        started_at=_T0 - timedelta(hours=2),
        ended_at=switched_at,
    )
    _add_epoch(db_conn, ok_no_turn, seq=1, harness="codex", started_at=switched_at, ended_at=None)
    _add_stream(db_conn, ok_no_turn, epoch=0, last_seq=5)

    ok_still_running = _create_agent(
        db_conn,
        status="running",
        harness="codex",
        last_active_at=_T0 - timedelta(hours=1),
        last_admission_at=_T0 - timedelta(minutes=2),
    )
    _add_epoch(
        db_conn,
        ok_still_running,
        seq=0,
        harness="meiva",
        started_at=_T0 - timedelta(hours=2),
        ended_at=switched_at,
    )
    _add_epoch(
        db_conn, ok_still_running, seq=1, harness="codex", started_at=switched_at, ended_at=None
    )
    _add_stream(db_conn, ok_still_running, epoch=0, last_seq=5)

    obs = observe_invariants(db_conn, now=_T0, idle_grace_seconds=30)

    assert [(v.agent_id, v.invariant, v.subject) for v in obs.i7] == [
        (bad_active, "I7", "epoch:0<1"),
        (bad_admitted, "I7", "epoch:0<1"),
    ]


def test_i6b_confirms_stalled_stream_after_two_rounds_and_dedups(
    db_conn: psycopg.Connection, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"

    stalled = _create_agent(db_conn, last_active_at=_T0 - timedelta(minutes=20))
    _add_epoch(db_conn, stalled, seq=0)
    _add_stream(db_conn, stalled, epoch=0, last_seq=10)

    healthy = _create_agent(db_conn, last_active_at=_T0 - timedelta(minutes=20))
    _add_epoch(db_conn, healthy, seq=0)
    _add_stream(db_conn, healthy, epoch=0, last_seq=10)

    transient = _create_agent(db_conn, last_active_at=_T0 - timedelta(minutes=20))
    _add_epoch(db_conn, transient, seq=0)
    _add_stream(db_conn, transient, epoch=0, last_seq=10)

    sent: list[tuple[int, str]] = []
    emitted: list[tuple[str, Mapping[str, object]]] = []

    def _run(now: datetime) -> str:
        return run_round(
            conn=db_conn,
            state_path=state_path,
            now=now,
            idle_grace_seconds=30,
            confirm_rounds=2,
            lead_agent=405,
            notify_agents=(405, 1818),
            send=lambda target, text: sent.append((target, text)),
            emit=lambda name, attrs: emitted.append((name, dict(attrs))),
        )

    _run(_T0)
    assert sent == []
    assert [name for name, _ in emitted] == [ROUND_EVENT_NAME]
    assert emitted[0][1]["baseline"] is True

    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE agents_meta SET last_active_at = %s WHERE id = ANY(%s)",
            (_T0 + timedelta(minutes=2), [stalled, healthy, transient]),
        )
        cur.execute(
            "UPDATE agent_runtime_streams SET last_seq = 12 WHERE agent_id = %s", (healthy,)
        )
    db_conn.commit()

    sent.clear()
    emitted.clear()
    _run(_T0 + timedelta(minutes=5))
    assert sent == []
    assert [name for name, _ in emitted] == [ROUND_EVENT_NAME]
    assert emitted[0][1]["i6b_count"] == 2
    assert emitted[0][1]["confirmed_new"] == 0

    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE agent_runtime_streams SET last_seq = 11 WHERE agent_id = %s", (transient,)
        )
    db_conn.commit()

    sent.clear()
    emitted.clear()
    _run(_T0 + timedelta(minutes=10))
    assert [target for target, _ in sent] == [405, 1818]
    for _target, body in sent:
        assert f"#{stalled}" in body
        assert "I6b" in body
        assert "last_seq=10" in body
    violation_events = [attrs for name, attrs in emitted if name == VIOLATION_EVENT_NAME]
    assert len(violation_events) == 1
    assert violation_events[0]["agent_id"] == stalled
    assert violation_events[0]["invariant"] == "I6b"
    assert violation_events[0]["streak"] == 2

    sent.clear()
    emitted.clear()
    _run(_T0 + timedelta(minutes=15))
    assert sent == []
    assert [name for name, _ in emitted] == [ROUND_EVENT_NAME]


def test_i6b_rearms_after_stream_recovers_and_stalls_again(
    db_conn: psycopg.Connection, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    stalled = _create_agent(db_conn, last_active_at=_T0 - timedelta(minutes=20))
    _add_epoch(db_conn, stalled, seq=0)
    _add_stream(db_conn, stalled, epoch=0, last_seq=10)

    sent: list[tuple[int, str]] = []

    def _run(now: datetime) -> None:
        run_round(
            conn=db_conn,
            state_path=state_path,
            now=now,
            idle_grace_seconds=30,
            confirm_rounds=2,
            lead_agent=405,
            notify_agents=(405, 1818),
            send=lambda target, text: sent.append((target, text)),
            emit=lambda _name, _attrs: None,
        )

    _run(_T0)
    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE agents_meta SET last_active_at = %s WHERE id = %s",
            (_T0 + timedelta(minutes=2), stalled),
        )
    db_conn.commit()
    _run(_T0 + timedelta(minutes=5))
    _run(_T0 + timedelta(minutes=10))
    assert [target for target, _ in sent] == [405, 1818]

    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE agent_runtime_streams SET last_seq = 14 WHERE agent_id = %s", (stalled,)
        )
    db_conn.commit()
    sent.clear()
    _run(_T0 + timedelta(minutes=15))
    assert sent == []

    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE agents_meta SET last_active_at = %s WHERE id = %s",
            (_T0 + timedelta(minutes=17), stalled),
        )
    db_conn.commit()
    _run(_T0 + timedelta(minutes=20))
    assert sent == []
    _run(_T0 + timedelta(minutes=25))
    assert [target for target, _ in sent] == [405, 1818]
    assert "last_seq=14" in sent[0][1]


def test_first_round_summarizes_existing_violations_once_to_405_without_spam(
    db_conn: psycopg.Connection, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"

    a_i4 = _create_agent(db_conn, status="idling", status_changed_at=_T0 - timedelta(minutes=5))
    _add_epoch(db_conn, a_i4, seq=0)
    ctx4 = _add_stream(db_conn, a_i4, epoch=0)
    _add_event(db_conn, a_i4, seq=1, epoch=0, context_id=ctx4, kind="turn_opened", turn_id=uuid4())

    switched_at = _T0 - timedelta(minutes=30)
    a_i7 = _create_agent(
        db_conn, status="idling", harness="codex", last_active_at=_T0 - timedelta(minutes=5)
    )
    _add_epoch(
        db_conn,
        a_i7,
        seq=0,
        harness="meiva",
        started_at=_T0 - timedelta(hours=2),
        ended_at=switched_at,
    )
    _add_epoch(db_conn, a_i7, seq=1, harness="codex", started_at=switched_at, ended_at=None)
    _add_stream(db_conn, a_i7, epoch=0, last_seq=5)

    sent: list[tuple[int, str]] = []
    emitted: list[tuple[str, Mapping[str, object]]] = []

    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0,
        idle_grace_seconds=30,
        confirm_rounds=2,
        lead_agent=405,
        notify_agents=(405, 1818),
        send=lambda target, text: sent.append((target, text)),
        emit=lambda name, attrs: emitted.append((name, dict(attrs))),
    )

    assert [target for target, _ in sent] == [405]
    summary = sent[0][1]
    assert f"#{a_i4}" in summary and "I4=1" in summary
    assert f"#{a_i7}" in summary and "I7=1" in summary
    assert [name for name, _ in emitted] == [ROUND_EVENT_NAME]
    assert emitted[0][1]["baseline"] is True
    assert emitted[0][1]["active_violations"] == 2

    for step in (5, 10):
        sent.clear()
        emitted.clear()
        run_round(
            conn=db_conn,
            state_path=state_path,
            now=_T0 + timedelta(minutes=step),
            idle_grace_seconds=30,
            confirm_rounds=2,
            lead_agent=405,
            notify_agents=(405, 1818),
            send=lambda target, text: sent.append((target, text)),
            emit=lambda name, attrs: emitted.append((name, dict(attrs))),
        )
        assert sent == []
        assert [name for name, _ in emitted] == [ROUND_EVENT_NAME]


def test_delivery_failures_retry_only_failed_recipient_without_duplicate_alerts(
    db_conn: psycopg.Connection, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"

    agent = _create_agent(db_conn, status="running", status_changed_at=_T0 - timedelta(minutes=5))
    _add_epoch(db_conn, agent, seq=0)
    ctx = _add_stream(db_conn, agent, epoch=0)
    _add_event(db_conn, agent, seq=1, epoch=0, context_id=ctx, kind="turn_opened", turn_id=uuid4())

    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0,
        idle_grace_seconds=30,
        confirm_rounds=2,
        lead_agent=405,
        notify_agents=(405, 1818),
        send=lambda _t, _m: None,
        emit=lambda _n, _a: None,
    )

    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE agents_meta SET status = 'idling', status_changed_at = %s WHERE id = %s",
            (_T0 + timedelta(minutes=1), agent),
        )
    db_conn.commit()

    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0 + timedelta(minutes=5),
        idle_grace_seconds=30,
        confirm_rounds=2,
        lead_agent=405,
        notify_agents=(405, 1818),
        send=lambda _t, _m: None,
        emit=lambda _n, _a: None,
    )

    delivered_r3: list[int] = []
    events_r3: list[str] = []

    def flaky_send(target: int, _text: str) -> None:
        if target == 1818:
            raise RuntimeError("transient gateway error")
        delivered_r3.append(target)

    line_r3 = run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0 + timedelta(minutes=10),
        idle_grace_seconds=30,
        confirm_rounds=2,
        lead_agent=405,
        notify_agents=(405, 1818),
        send=flaky_send,
        emit=lambda name, _attrs: events_r3.append(name),
    )
    assert delivered_r3 == [405]
    assert events_r3 == [VIOLATION_EVENT_NAME, ROUND_EVENT_NAME]
    assert "notify_failures=1" in line_r3

    delivered_r4: list[int] = []
    events_r4: list[str] = []
    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0 + timedelta(minutes=15),
        idle_grace_seconds=30,
        confirm_rounds=2,
        lead_agent=405,
        notify_agents=(405, 1818),
        send=lambda target, _text: delivered_r4.append(target),
        emit=lambda name, _attrs: events_r4.append(name),
    )
    assert delivered_r4 == [1818]
    assert events_r4 == [ROUND_EVENT_NAME]


def test_state_file_round_trip_and_corrupt_recovery(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    original = MonitorState(
        initialized=True,
        violations={
            "I4:405:turn:abc": ViolationRecord(
                invariant="I4",
                agent_id=405,
                subject="turn:abc",
                evidence="status=idling",
                streak=2,
                reported=True,
                notified_targets=(405, 1818),
                event_emitted=True,
            )
        },
        watermarks={405: StreamWatermark(last_seq=19019, baseline_active_at=_T0)},
    )
    write_state(path, original)
    assert read_state(path) == original

    path.write_text("{corrupt json", encoding="utf-8")
    assert read_state(path) == MonitorState()
