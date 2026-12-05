from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import psycopg
import pytest

from base.cluster.machine import MachineIdentityReader
from base.daemon.schedules.inputs import ScheduleInputs
from base.db import Database
from base.deploy.tests.db_authority_tests import AuthorityCluster
from base.native_process.loaded_commit import LoadedCommit
from base.telemetry import EventPipeline
from schedules.jobs.telemetry_event import EventLevel
from schedules.jobs.watch.runtime_invariant_watch import (
    DELIVERY_EXHAUSTED_EVENT_NAME,
    ROUND_EVENT_NAME,
    STATE_RESET_EVENT_NAME,
    VIOLATION_EVENT_NAME,
    WatchConfig,
    default_emitter,
    observe_invariants,
    read_state,
    run_round,
    run_schedule_round,
    watch_once,
    write_state,
)
from schedules.plans.watch.runtime_invariant_rule import (
    MonitorState,
    StateReset,
    StreamWatermark,
    ViolationRecord,
)

_T0 = datetime(2025, 1, 15, 12, 0, 0, tzinfo=UTC)
_CFG = WatchConfig()


def _digest(label: str) -> bytes:
    return hashlib.sha256(label.encode("utf-8")).digest()


def _set_status(
    conn: psycopg.Connection,
    agent_id: int,
    *,
    status: str,
    status_changed_at: datetime,
) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE agents_meta SET status = %s WHERE id = %s", (status, agent_id))
        cur.execute(
            "UPDATE agents_meta SET status_changed_at = %s WHERE id = %s",
            (status_changed_at, agent_id),
        )
    conn.commit()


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
    runtime_source_key: bytes | None = None,
    content: str | None = None,
    mode: str = "prefix",
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO agent_publications (
                agent_id, source_key, runtime_source_key, content, mode, suggestions, created_at
            ) VALUES (%s, %s, %s, %s, %s, '[]'::jsonb, %s)
            """,
            (agent_id, business_key, runtime_source_key, content, mode, _T0),
        )
    conn.commit()


@pytest.mark.parametrize("role", ["meiva_gateway", "meiva_g0_gateway"])
def test_watch_queries_run_with_gateway_privileges(
    authority_postgres: AuthorityCluster, role: str
) -> None:
    cluster = authority_postgres
    if role == "meiva_gateway":
        with cluster.admin() as conn, conn.transaction():
            _ = conn.execute("SET LOCAL ROLE meiva_gateway")
            assert conn.execute("SELECT current_user").fetchone() == (role,)
            observed = observe_invariants(
                conn, now=_T0, idle_grace_seconds=30, acked_check_window=20
            )
    else:
        with cluster.connect_class("gateway") as conn:
            assert conn.execute("SELECT session_user, current_user").fetchone() == (role, role)
            observed = observe_invariants(
                conn, now=_T0, idle_grace_seconds=30, acked_check_window=20
            )
    assert observed.streams == ()
    assert observed.i4 == observed.i6a == observed.i7 == ()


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
        turn_id=uuid4(),
    )

    ok_running = _create_agent(
        db_conn, status="running", status_changed_at=_T0 - timedelta(minutes=5)
    )
    _add_epoch(db_conn, ok_running, seq=0)
    ctx_run = _add_stream(db_conn, ok_running, epoch=0)
    run_turn = uuid4()
    _add_event(
        db_conn,
        ok_running,
        seq=1,
        epoch=0,
        context_id=ctx_run,
        kind="turn_opened",
        turn_id=run_turn,
    )

    ok_grace = _create_agent(
        db_conn, status="idling", status_changed_at=_T0 - timedelta(seconds=10)
    )
    _add_epoch(db_conn, ok_grace, seq=0)
    ctx_grace = _add_stream(db_conn, ok_grace, epoch=0)
    grace_turn = uuid4()
    _add_event(
        db_conn,
        ok_grace,
        seq=1,
        epoch=0,
        context_id=ctx_grace,
        kind="turn_opened",
        turn_id=grace_turn,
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
    assert obs.i4_suspended_keys == {
        f"I4:{ok_running}:turn:{run_turn}",
        f"I4:{ok_grace}:turn:{grace_turn}",
    }


def test_i4_pauses_on_running_and_grace_without_resetting_streak_or_realerting(
    db_conn: psycopg.Connection, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    agent = _create_agent(db_conn, status="idling", status_changed_at=_T0 - timedelta(minutes=5))
    _add_epoch(db_conn, agent, seq=0)
    ctx = _add_stream(db_conn, agent, epoch=0)
    turn1 = uuid4()
    _add_event(db_conn, agent, seq=1, epoch=0, context_id=ctx, kind="turn_opened", turn_id=turn1)

    sent: list[tuple[int, str]] = []

    def _run(now: datetime) -> None:
        run_round(
            conn=db_conn,
            state_path=state_path,
            now=now,
            config=_CFG,
            send=lambda target, text: sent.append((target, text)),
            emit=lambda _n, _a, _l: None,
        )

    _run(_T0)
    assert sent == []

    _set_status(db_conn, agent, status="running", status_changed_at=_T0 + timedelta(minutes=2))
    _run(_T0 + timedelta(minutes=5))
    assert sent == []

    _set_status(db_conn, agent, status="idling", status_changed_at=_T0 + timedelta(minutes=7))
    _run(_T0 + timedelta(minutes=10))
    assert [t for t, _ in sent] == [405, 1818]
    assert str(turn1) in sent[0][1]

    sent.clear()
    _set_status(db_conn, agent, status="running", status_changed_at=_T0 + timedelta(minutes=12))
    _run(_T0 + timedelta(minutes=15))
    _set_status(
        db_conn, agent, status="idling", status_changed_at=_T0 + timedelta(minutes=19, seconds=50)
    )
    _run(_T0 + timedelta(minutes=20))
    _run(_T0 + timedelta(minutes=25))
    assert sent == []

    _add_event(db_conn, agent, seq=2, epoch=0, context_id=ctx, kind="turn_ended", turn_id=turn1)
    _run(_T0 + timedelta(minutes=30))
    turn2 = uuid4()
    _add_event(db_conn, agent, seq=3, epoch=0, context_id=ctx, kind="turn_opened", turn_id=turn2)
    _run(_T0 + timedelta(minutes=35))
    assert sent == []
    _run(_T0 + timedelta(minutes=40))
    assert [t for t, _ in sent] == [405, 1818]
    assert str(turn2) in sent[0][1]


def test_i6a_respects_terminal_with_publication_and_bounded_acked_window(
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

    bad_missing_no_pub = _create_agent(db_conn)
    _add_epoch(db_conn, bad_missing_no_pub, seq=0)
    ctx_m = _add_stream(db_conn, bad_missing_no_pub, epoch=0)
    src_m = _add_event(
        db_conn,
        bad_missing_no_pub,
        seq=1,
        epoch=0,
        context_id=ctx_m,
        kind="reply",
        provenance="native",
        checkpoint_id="ckpt-2",
    )
    _add_effect(
        db_conn,
        bad_missing_no_pub,
        kind="publication",
        effect_no=1,
        business_key="reply:missing-no-pub",
        state="missing_evidence",
        source_key=src_m,
    )

    ok_missing_with_pub = _create_agent(db_conn)
    _add_epoch(db_conn, ok_missing_with_pub, seq=0)
    ctx_mp = _add_stream(db_conn, ok_missing_with_pub, epoch=0)
    src_mp = _add_event(
        db_conn,
        ok_missing_with_pub,
        seq=1,
        epoch=0,
        context_id=ctx_mp,
        kind="reply",
        provenance="native",
        checkpoint_id="ckpt-3",
    )
    _add_effect(
        db_conn,
        ok_missing_with_pub,
        kind="publication",
        effect_no=1,
        business_key="reply:conflict-but-delivered",
        state="missing_evidence",
        source_key=src_mp,
    )
    _add_publication(
        db_conn,
        ok_missing_with_pub,
        business_key="reply:conflict-but-delivered",
        content="delivered",
    )

    bad_acked_window = _create_agent(db_conn)
    _add_epoch(db_conn, bad_acked_window, seq=0)
    ctx_aw = _add_stream(db_conn, bad_acked_window, epoch=0)
    src_old = _add_event(
        db_conn,
        bad_acked_window,
        seq=1,
        epoch=0,
        context_id=ctx_aw,
        kind="reply",
        provenance="native",
        checkpoint_id="ckpt-4",
    )
    src_new = _add_event(
        db_conn,
        bad_acked_window,
        seq=2,
        epoch=0,
        context_id=ctx_aw,
        kind="reply",
        provenance="native",
        checkpoint_id="ckpt-5",
    )
    _add_effect(
        db_conn,
        bad_acked_window,
        kind="publication",
        effect_no=1,
        business_key="reply:old-acked-missing",
        state="acked",
        source_key=src_old,
    )
    _add_effect(
        db_conn,
        bad_acked_window,
        kind="publication",
        effect_no=2,
        business_key="reply:new-acked-missing",
        state="acked",
        source_key=src_new,
    )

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

    obs = observe_invariants(db_conn, now=_T0, idle_grace_seconds=30, acked_check_window=1)

    assert [(v.agent_id, v.invariant, v.subject) for v in obs.i6a] == [
        (bad_pending, "I6a", "effect:1"),
        (bad_missing_no_pub, "I6a", "effect:1"),
        (bad_acked_window, "I6a", "effect:2"),
    ]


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


def test_i6b_does_not_false_positive_when_seal_precedes_persist_last_active(
    db_conn: psycopg.Connection, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    agent = _create_agent(db_conn, last_active_at=_T0 - timedelta(minutes=20))
    _add_epoch(db_conn, agent, seq=0)
    _add_stream(db_conn, agent, epoch=0, last_seq=10)

    sent: list[tuple[int, str]] = []
    emitted: list[tuple[str, Mapping[str, object], EventLevel]] = []

    def _run(now: datetime) -> None:
        run_round(
            conn=db_conn,
            state_path=state_path,
            now=now,
            config=_CFG,
            send=lambda target, text: sent.append((target, text)),
            emit=lambda name, attrs, level: emitted.append((name, dict(attrs), level)),
        )

    _run(_T0)
    _run(_T0 + timedelta(minutes=5))
    with db_conn.cursor() as cur:
        cur.execute("UPDATE agent_runtime_streams SET last_seq = 14 WHERE agent_id = %s", (agent,))
    db_conn.commit()
    _run(_T0 + timedelta(minutes=10))

    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE agents_meta SET last_active_at = %s WHERE id = %s",
            (_T0 + timedelta(minutes=10, seconds=1), agent),
        )
    db_conn.commit()
    _run(_T0 + timedelta(minutes=15))
    _run(_T0 + timedelta(minutes=20))
    _run(_T0 + timedelta(minutes=25))

    assert sent == []
    assert [n for n, _, _ in emitted if n == VIOLATION_EVENT_NAME] == []


def test_i6b_confirms_stalled_stream_after_two_rounds_and_dedups(
    db_conn: psycopg.Connection, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    stalled = _create_agent(db_conn, last_active_at=_T0 - timedelta(minutes=20))
    _add_epoch(db_conn, stalled, seq=0)
    _add_stream(db_conn, stalled, epoch=0, last_seq=10)
    transient = _create_agent(db_conn, last_active_at=_T0 - timedelta(minutes=20))
    _add_epoch(db_conn, transient, seq=0)
    _add_stream(db_conn, transient, epoch=0, last_seq=10)

    sent: list[tuple[int, str]] = []
    emitted: list[tuple[str, Mapping[str, object], EventLevel]] = []

    def _run(now: datetime) -> None:
        run_round(
            conn=db_conn,
            state_path=state_path,
            now=now,
            config=_CFG,
            send=lambda target, text: sent.append((target, text)),
            emit=lambda name, attrs, level: emitted.append((name, dict(attrs), level)),
        )

    _run(_T0)
    _run(_T0 + timedelta(minutes=5))

    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE agents_meta SET last_active_at = %s WHERE id = ANY(%s)",
            (_T0 + timedelta(minutes=7), [stalled, transient]),
        )
    db_conn.commit()
    _run(_T0 + timedelta(minutes=10))
    assert sent == []

    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE agent_runtime_streams SET last_seq = 11 WHERE agent_id = %s", (transient,)
        )
    db_conn.commit()
    emitted.clear()
    _run(_T0 + timedelta(minutes=15))
    assert [target for target, _ in sent] == [405, 1818]
    assert f"#{stalled}" in sent[0][1] and "I6b" in sent[0][1] and "last_seq=10" in sent[0][1]
    assert f"#{transient}" not in sent[0][1]
    v_events = [attrs for name, attrs, _ in emitted if name == VIOLATION_EVENT_NAME]
    assert len(v_events) == 1 and v_events[0]["agent_id"] == stalled
    round_attrs = [attrs for name, attrs, _ in emitted if name == ROUND_EVENT_NAME][-1]
    assert round_attrs["confirmed_i6b_count"] == 1

    sent.clear()
    emitted.clear()
    _run(_T0 + timedelta(minutes=20))
    assert sent == []
    assert [name for name, _, _ in emitted] == [ROUND_EVENT_NAME]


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
            config=_CFG,
            send=lambda target, text: sent.append((target, text)),
            emit=lambda _n, _a, _l: None,
        )

    _run(_T0)
    _run(_T0 + timedelta(minutes=5))
    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE agents_meta SET last_active_at = %s WHERE id = %s",
            (_T0 + timedelta(minutes=7), stalled),
        )
    db_conn.commit()
    _run(_T0 + timedelta(minutes=10))
    _run(_T0 + timedelta(minutes=15))
    assert [target for target, _ in sent] == [405, 1818]

    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE agent_runtime_streams SET last_seq = 14 WHERE agent_id = %s", (stalled,)
        )
    db_conn.commit()
    sent.clear()
    _run(_T0 + timedelta(minutes=20))
    _run(_T0 + timedelta(minutes=25))
    assert sent == []

    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE agents_meta SET last_active_at = %s WHERE id = %s",
            (_T0 + timedelta(minutes=27), stalled),
        )
    db_conn.commit()
    _run(_T0 + timedelta(minutes=30))
    assert sent == []
    _run(_T0 + timedelta(minutes=35))
    assert [target for target, _ in sent] == [405, 1818]
    assert "last_seq=14" in sent[0][1]


def test_crash_mid_send_redelivers_at_least_once_and_keeps_retrying_after_threshold(
    db_conn: psycopg.Connection, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    cfg = WatchConfig(max_delivery_attempts=2)
    agent = _create_agent(db_conn, status="idling", status_changed_at=_T0 - timedelta(minutes=5))
    _add_epoch(db_conn, agent, seq=0)
    ctx = _add_stream(db_conn, agent, epoch=0)
    _add_event(db_conn, agent, seq=1, epoch=0, context_id=ctx, kind="turn_opened", turn_id=uuid4())

    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0,
        config=cfg,
        send=lambda _t, _m: None,
        emit=lambda _n, _a, _l: None,
    )

    def kill_in_send(target: int, _text: str) -> None:
        if target == 405:
            raise SystemExit(137)

    with pytest.raises(SystemExit):
        run_round(
            conn=db_conn,
            state_path=state_path,
            now=_T0 + timedelta(minutes=5),
            config=cfg,
            send=kill_in_send,
            emit=lambda _n, _a, _l: None,
        )

    after_crash, reset_reason = read_state(state_path)
    assert reset_reason is None
    record = next(iter(after_crash.violations.values()))
    assert record.delivery_attempts == {405: 1}
    assert 405 not in record.notified_targets

    sent_r3: list[int] = []

    def fail_1818(target: int, _text: str) -> None:
        if target == 1818:
            raise RuntimeError("gateway timeout")
        sent_r3.append(target)

    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0 + timedelta(minutes=10),
        config=cfg,
        send=fail_1818,
        emit=lambda _n, _a, _l: None,
    )
    assert sent_r3 == [405]

    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0 + timedelta(minutes=15),
        config=cfg,
        send=fail_1818,
        emit=lambda _n, _a, _l: None,
    )

    exhausted_events: list[tuple[Mapping[str, object], EventLevel]] = []
    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0 + timedelta(minutes=20),
        config=cfg,
        send=fail_1818,
        emit=lambda name, attrs, lvl: (
            exhausted_events.append((dict(attrs), lvl))
            if name == DELIVERY_EXHAUSTED_EVENT_NAME
            else None
        ),
    )
    assert len(exhausted_events) == 1
    assert exhausted_events[0][0]["target_agent_id"] == 1818
    assert exhausted_events[0][0]["attempts"] == 2
    assert exhausted_events[0][1] == "error"

    sent_r6: list[int] = []
    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0 + timedelta(minutes=25),
        config=cfg,
        send=lambda target, _text: sent_r6.append(target),
        emit=lambda name, attrs, lvl: (
            exhausted_events.append((dict(attrs), lvl))
            if name == DELIVERY_EXHAUSTED_EVENT_NAME
            else None
        ),
    )
    assert sent_r6 == [1818]
    assert len(exhausted_events) == 1

    sent_r7: list[int] = []
    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0 + timedelta(minutes=30),
        config=cfg,
        send=lambda target, _text: sent_r7.append(target),
        emit=lambda _n, _a, _l: None,
    )
    assert sent_r7 == []


def test_per_invariant_sections_never_crowd_out_another_invariant(
    db_conn: psycopg.Connection, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    cfg = WatchConfig(max_alerts_per_message=2)
    for _ in range(4):
        aid = _create_agent(db_conn, status="idling", status_changed_at=_T0 - timedelta(minutes=5))
        _add_epoch(db_conn, aid, seq=0)
        ctx = _add_stream(db_conn, aid, epoch=0)
        _add_event(
            db_conn, aid, seq=1, epoch=0, context_id=ctx, kind="turn_opened", turn_id=uuid4()
        )

    switched_at = _T0 - timedelta(minutes=20)
    i7_agents: list[int] = []
    for _ in range(2):
        aid = _create_agent(
            db_conn, status="idling", harness="codex", last_active_at=_T0 - timedelta(minutes=5)
        )
        _add_epoch(
            db_conn,
            aid,
            seq=0,
            harness="meiva",
            started_at=_T0 - timedelta(hours=2),
            ended_at=switched_at,
        )
        _add_epoch(db_conn, aid, seq=1, harness="codex", started_at=switched_at, ended_at=None)
        _add_stream(db_conn, aid, epoch=0, last_seq=5)
        i7_agents.append(aid)

    sent: list[tuple[int, str]] = []
    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0,
        config=cfg,
        send=lambda t, m: sent.append((t, m)),
        emit=lambda _n, _a, _l: None,
    )
    assert sent == []

    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0 + timedelta(minutes=5),
        config=cfg,
        send=lambda t, m: sent.append((t, m)),
        emit=lambda _n, _a, _l: None,
    )
    assert [t for t, _ in sent] == [405, 1818]
    for _t, body in sent:
        assert "### I4 (4 total)" in body
        assert "... and 2 more I4 violation(s) omitted" in body
        assert "### I7 (2 total)" in body
        for aid in i7_agents:
            assert f"#{aid}" in body


def test_corrupt_state_emits_warning_and_marks_next_alert_as_possible_repeat(
    db_conn: psycopg.Connection, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    agent = _create_agent(db_conn, status="idling", status_changed_at=_T0 - timedelta(minutes=5))
    _add_epoch(db_conn, agent, seq=0)
    ctx = _add_stream(db_conn, agent, epoch=0)
    _add_event(db_conn, agent, seq=1, epoch=0, context_id=ctx, kind="turn_opened", turn_id=uuid4())

    state_path.write_text("{corrupt-json", encoding="utf-8")
    sent: list[tuple[int, str]] = []
    emitted: list[tuple[str, Mapping[str, object], EventLevel]] = []

    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0,
        config=_CFG,
        send=lambda t, m: sent.append((t, m)),
        emit=lambda n, a, lvl: emitted.append((n, dict(a), lvl)),
    )
    assert sent == []
    resets = [(attrs, lvl) for n, attrs, lvl in emitted if n == STATE_RESET_EVENT_NAME]
    assert resets == [
        (
            {
                "reason": "corrupt",
                "checked_streams": 1,
                "live_violations": 1,
            },
            "warning",
        )
    ]

    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0 + timedelta(minutes=5),
        config=_CFG,
        send=lambda t, m: sent.append((t, m)),
        emit=lambda n, a, lvl: emitted.append((n, dict(a), lvl)),
    )
    assert [t for t, _ in sent] == [405, 1818]
    for _t, body in sent:
        assert f"WARNING: state file was corrupted and reset at {_T0.isoformat()}" in body


def test_missing_state_emits_info_and_stamps_reset_time_on_next_alert(
    db_conn: psycopg.Connection, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    agent = _create_agent(db_conn, status="idling", status_changed_at=_T0 - timedelta(minutes=5))
    _add_epoch(db_conn, agent, seq=0)
    ctx = _add_stream(db_conn, agent, epoch=0)
    _add_event(db_conn, agent, seq=1, epoch=0, context_id=ctx, kind="turn_opened", turn_id=uuid4())

    emitted: list[tuple[str, Mapping[str, object], EventLevel]] = []
    sent: list[tuple[int, str]] = []

    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0,
        config=_CFG,
        send=lambda t, m: sent.append((t, m)),
        emit=lambda n, a, lvl: emitted.append((n, dict(a), lvl)),
    )
    assert sent == []
    resets = [(attrs, lvl) for n, attrs, lvl in emitted if n == STATE_RESET_EVENT_NAME]
    assert resets == [
        (
            {
                "reason": "missing",
                "checked_streams": 1,
                "live_violations": 1,
            },
            "info",
        )
    ]

    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0 + timedelta(minutes=5),
        config=_CFG,
        send=lambda t, m: sent.append((t, m)),
        emit=lambda n, a, lvl: emitted.append((n, dict(a), lvl)),
    )
    assert [t for t, _ in sent] == [405, 1818]
    for _t, body in sent:
        assert f"NOTE: state file was missing and initialized at {_T0.isoformat()}" in body

    state_after, reason_after = read_state(state_path)
    assert reason_after is None
    assert state_after.pending_reset_notice_targets == ()
    assert state_after.reset_notice is None


def test_busy_cluster_rotating_transient_pending_keeps_confirmed_gauge_zero(
    db_conn: psycopg.Connection, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    agent = _create_agent(db_conn)
    _add_epoch(db_conn, agent, seq=0)
    ctx = _add_stream(db_conn, agent, epoch=0)

    sent: list[tuple[int, str]] = []
    emitted: list[tuple[str, Mapping[str, object], EventLevel]] = []

    for idx in range(1, 5):
        if idx > 1:
            with db_conn.cursor() as cur:
                cur.execute(
                    "UPDATE agent_runtime_effects SET state = 'acked' WHERE agent_id = %s AND effect_no = %s",
                    (agent, idx - 1),
                )
            db_conn.commit()
        src = _add_event(
            db_conn,
            agent,
            seq=idx,
            epoch=0,
            context_id=ctx,
            kind="reply",
            provenance="native",
            checkpoint_id=f"ckpt-{idx}",
        )
        _add_effect(
            db_conn,
            agent,
            kind="publication",
            effect_no=idx,
            business_key=f"reply:{idx}",
            state="pending",
            source_key=src,
        )
        if idx > 1:
            prev_key = f"reply:{idx - 1}"
            _add_publication(db_conn, agent, business_key=prev_key, content="ok")
        run_round(
            conn=db_conn,
            state_path=state_path,
            now=_T0 + timedelta(minutes=5 * idx),
            config=_CFG,
            send=lambda t, m: sent.append((t, m)),
            emit=lambda n, a, lvl: emitted.append((n, dict(a), lvl)),
        )

    assert sent == []
    round_events = [attrs for n, attrs, _ in emitted if n == ROUND_EVENT_NAME]
    assert len(round_events) == 4
    assert all(attrs["i6a_count"] == 1 for attrs in round_events)
    assert all(attrs["confirmed_i6a_count"] == 0 for attrs in round_events)


def test_hidden_idling_agent_violations_are_monitored(
    db_conn: psycopg.Connection, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    agent = _create_agent(db_conn, status="idling", status_changed_at=_T0 - timedelta(minutes=5))
    with db_conn.cursor() as cur:
        _ = cur.execute("UPDATE agents_meta SET display_to_user = FALSE WHERE id = %s", (agent,))
    db_conn.commit()
    _add_epoch(db_conn, agent, seq=0)
    ctx = _add_stream(db_conn, agent, epoch=0)
    _add_event(db_conn, agent, seq=1, epoch=0, context_id=ctx, kind="turn_opened", turn_id=uuid4())

    sent: list[tuple[int, str]] = []
    emitted: list[tuple[str, Mapping[str, object], EventLevel]] = []

    for step in (0, 5, 10):
        line = run_round(
            conn=db_conn,
            state_path=state_path,
            now=_T0 + timedelta(minutes=step),
            config=_CFG,
            send=lambda target, text: sent.append((target, text)),
            emit=lambda name, attrs, level: emitted.append((name, dict(attrs), level)),
        )

    assert tuple(target for target, _ in sent) == _CFG.notify_agents
    assert "active=1" in line
    assert [n for n, _, _ in emitted if n == VIOLATION_EVENT_NAME] == [VIOLATION_EVENT_NAME]
    round_attrs = [attrs for n, attrs, _ in emitted if n == ROUND_EVENT_NAME][-1]
    assert round_attrs["active_violations"] == 1
    assert round_attrs["confirmed_i4_count"] == 1


def test_delivery_failures_retry_only_failed_recipient_without_duplicate_alerts(
    db_conn: psycopg.Connection, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    agent = _create_agent(db_conn, status="idling", status_changed_at=_T0 - timedelta(minutes=5))
    _add_epoch(db_conn, agent, seq=0)
    ctx = _add_stream(db_conn, agent, epoch=0)
    _add_event(db_conn, agent, seq=1, epoch=0, context_id=ctx, kind="turn_opened", turn_id=uuid4())

    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0,
        config=_CFG,
        send=lambda _t, _m: None,
        emit=lambda _n, _a, _l: None,
    )

    delivered_r2: list[int] = []
    events_r2: list[str] = []

    def flaky_send(target: int, _text: str) -> None:
        if target == 1818:
            raise RuntimeError("transient gateway error")
        delivered_r2.append(target)

    line_r2 = run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0 + timedelta(minutes=5),
        config=_CFG,
        send=flaky_send,
        emit=lambda name, _attrs, _lvl: events_r2.append(name),
    )
    assert delivered_r2 == [405]
    assert events_r2 == [VIOLATION_EVENT_NAME, ROUND_EVENT_NAME]
    assert "notify_failures=1" in line_r2

    delivered_r3: list[int] = []
    events_r3: list[str] = []
    run_round(
        conn=db_conn,
        state_path=state_path,
        now=_T0 + timedelta(minutes=10),
        config=_CFG,
        send=lambda target, _text: delivered_r3.append(target),
        emit=lambda name, _attrs, _lvl: events_r3.append(name),
    )
    assert delivered_r3 == [1818]
    assert events_r3 == [ROUND_EVENT_NAME]


class _ConnContext:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def __enter__(self) -> psycopg.Connection:
        return self._conn

    def __exit__(self, *_exc: object) -> None:
        return None


class _FakeDatabase:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def connect(self, *, autocommit: bool = False) -> _ConnContext:
        _ = autocommit
        return _ConnContext(self._conn)


def test_watch_once_dry_run_and_run_schedule_round(
    db_conn: psycopg.Connection,
    tmp_path: Path,
    machine_identity: MachineIdentityReader,
) -> None:
    state_path = tmp_path / "state.json"
    agent = _create_agent(db_conn, status="idling", status_changed_at=_T0 - timedelta(minutes=5))
    _add_epoch(db_conn, agent, seq=0)
    ctx = _add_stream(db_conn, agent, epoch=0)
    _add_event(db_conn, agent, seq=1, epoch=0, context_id=ctx, kind="turn_opened", turn_id=uuid4())

    fake_inputs = ScheduleInputs(
        database=lambda: cast(Database, _FakeDatabase(db_conn)),
        producer=lambda: cast(EventPipeline, object()),
        image=LoadedCommit(source_root=tmp_path, sha="abc123"),
        machine=machine_identity,
        home=tmp_path,
    )
    sent: list[tuple[int, str]] = []
    emitted: list[tuple[str, Mapping[str, object], EventLevel]] = []
    printed: list[str] = []

    def fake_writer(
        event_name: str,
        attributes: Mapping[str, object],
        *,
        process: str,
        producer: Callable[[], EventPipeline],
        machine_reader: Callable[[], str],
        image: LoadedCommit,
        home: Path,
        level: EventLevel = "info",
    ) -> None:
        _ = (process, producer, machine_reader, image, home)
        emitted.append((event_name, dict(attributes), level))

    rendered = watch_once(
        _T0,
        inputs=fake_inputs,
        state_path=state_path,
        now=_T0,
        config=_CFG,
        send=lambda target, text: sent.append((target, text)),
        dry_run=True,
        timezone_name="UTC",
        printer=printed.append,
        writer=fake_writer,
    )
    assert "dry_run=1" in rendered and "i4=1" in rendered and f"#{agent}" in rendered
    assert printed == [rendered]
    assert not state_path.exists()
    assert sent == []
    assert emitted == []

    live_line = run_schedule_round(
        inputs=fake_inputs,
        state_path=state_path,
        now=_T0,
        process="runtime-invariant-watch",
        config=_CFG,
        send=lambda target, text: sent.append((target, text)),
        writer=fake_writer,
    )
    assert "round streams=1" in live_line
    assert state_path.exists()
    assert sent == []
    assert [name for name, _, _ in emitted] == [STATE_RESET_EVENT_NAME, ROUND_EVENT_NAME]
    assert emitted[0][1]["reason"] == "missing"
    assert emitted[0][2] == "info"


def test_default_emitter_forwards_level_and_schedule_metadata(
    tmp_path: Path,
    machine_identity: MachineIdentityReader,
) -> None:
    calls: list[dict[str, object]] = []
    sentinel_pipeline = cast(EventPipeline, object())
    image = LoadedCommit(source_root=tmp_path, sha="deadbeef")
    fake_inputs = ScheduleInputs(
        database=lambda: cast(Database, object()),
        producer=lambda: sentinel_pipeline,
        image=image,
        machine=machine_identity,
        home=tmp_path,
    )

    def capture(
        event_name: str,
        attributes: Mapping[str, object],
        *,
        process: str,
        producer: Callable[[], EventPipeline],
        machine_reader: Callable[[], str],
        image: LoadedCommit,
        home: Path,
        level: EventLevel = "info",
    ) -> None:
        calls.append(
            {
                "event_name": event_name,
                "attributes": dict(attributes),
                "process": process,
                "producer": producer,
                "machine": machine_reader(),
                "image": image,
                "home": home,
                "level": level,
            }
        )

    emit = default_emitter(fake_inputs, "runtime-invariant-watch", writer=capture)
    emit(STATE_RESET_EVENT_NAME, {"reason": "corrupt"}, "warning")

    assert len(calls) == 1
    assert calls[0]["event_name"] == STATE_RESET_EVENT_NAME
    assert calls[0]["process"] == "runtime-invariant-watch"
    assert calls[0]["level"] == "warning"
    assert calls[0]["machine"] == machine_identity.name()
    assert calls[0]["image"] == image
    assert calls[0]["home"] == tmp_path


def test_state_file_round_trip_preserves_attempts_and_detects_missing_and_corrupt(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state.json"
    empty, missing_reason = read_state(path)
    assert empty == MonitorState() and missing_reason == "missing"

    original = MonitorState(
        violations={
            "I4:405:turn:abc": ViolationRecord(
                invariant="I4",
                agent_id=405,
                subject="turn:abc",
                evidence="status=idling",
                streak=2,
                notified_targets=(405,),
                delivery_attempts={405: 1, 1818: 2},
                event_emitted=True,
            )
        },
        watermarks={405: StreamWatermark(last_seq=19019, baseline_active_at=_T0, settled=False)},
        pending_reset_notice_targets=(1818,),
        reset_notice=StateReset(reason="corrupt", at=_T0),
    )
    write_state(path, original)
    loaded, loaded_reason = read_state(path)
    assert loaded == original and loaded_reason is None

    path.write_text("{corrupt json", encoding="utf-8")
    corrupt_state, corrupt_reason = read_state(path)
    assert corrupt_state == MonitorState() and corrupt_reason == "corrupt"
