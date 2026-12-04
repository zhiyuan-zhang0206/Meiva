from __future__ import annotations

import re
from datetime import UTC, datetime
from json import dumps
from pathlib import Path
from random import SystemRandom
from uuid import uuid4

import psycopg
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime, settle_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from base.agents.epochs.extent import extent_reader_at
from base.agents.epochs.write import SwitchFacts, harness_switch
from base.agents.history.transcript_timeline.record.harness import wire_id
from base.agents.messages.harness_input_key import row_input_key
from base.agents.runtime_events.model import EffectKind
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.db import Database, create_agent
from base.events.live.bus import EventBus
from base.lm.harness import TurnOrigin, TurnStarted
from base.lm.harness.antigravity.transcript.input_store import (
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.registration import SecureRandom
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.paths import harness_sessions_dir
from scripts.data_plane_ops.backfill_ended_epoch_binding import (
    BackfillStatus,
    backfill_ended_epoch_binding,
    estimate_backlog_publications,
)
from services.agent_runner.agent_host.scheduling.record_recovery.host_recovery import (
    HostRecordRecovery,
)
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts
from services.agent_runner.agent_host.timeline.runtime_timeline_effects import (
    publication_settler,
    reconcile_effects,
)

_MACHINE = "backfill-ended-epoch-test"
_STAMP = datetime(2026, 12, 4, 4, 0, tzinfo=UTC).isoformat()


def _agy_path(home: Path, session_id: str) -> Path:
    return (
        home
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / session_id
        / ".system_generated"
        / "logs"
        / "transcript_full.jsonl"
    )


def _claude_path(home: Path, workspace: Path, session_id: str) -> Path:
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(workspace))
    return home / ".claude" / "projects" / slug / f"{session_id}.jsonl"


def _append_agy_turn(path: Path, *, input_key: str, input_text: str, reply_text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.stat().st_size == 0:
        header = (
            dumps({"type": "PLANNER_RESPONSE", "status": "GENERATING", "created_at": _STAMP}) + "\n"
        )
        _ = path.write_bytes(header.encode("utf-8"))
    offset = path.stat().st_size
    user_row = (
        dumps(
            {
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": _STAMP,
                "content": input_text,
            }
        )
        + "\n"
    )
    reply_row = (
        dumps(
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _STAMP,
                "content": reply_text,
            }
        )
        + "\n"
    )
    with path.open("ab") as handle:
        _ = handle.write((user_row + reply_row).encode("utf-8"))
    ledger = inputs_path(path)
    record_sent_input(
        ledger,
        key=input_key,
        min_offset=offset,
        text_sha256=text_sha256(input_text),
        image_count=0,
    )
    record_bound_inputs(ledger, {offset: input_key})


def _append_claude_turn(
    path: Path, *, input_key: str, input_text: str, reply_text: str, turn_tag: str
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, object]] = []
    if not path.exists() or path.stat().st_size == 0:
        rows.append({"type": "last-prompt"})
    rows.extend(
        [
            {
                "type": "user",
                "uuid": wire_id("claude_code", input_key),
                "timestamp": _STAMP,
                "promptId": f"prompt-{turn_tag}",
                "message": {"role": "user", "content": input_text},
            },
            {
                "type": "assistant",
                "uuid": f"asst-{turn_tag}",
                "timestamp": _STAMP,
                "apiBlockIndex": 0,
                "message": {
                    "id": f"msg-{turn_tag}",
                    "role": "assistant",
                    "model": "claude-fable-5-2",
                    "content": [{"type": "text", "text": reply_text}],
                },
            },
        ]
    )
    with path.open("ab") as handle:
        _ = handle.write(("".join(dumps(row) + "\n" for row in rows)).encode("utf-8"))


def _insert_claimed_chat(db_conn: psycopg.Connection, agent_id: int, content: str) -> str:
    with db_conn.transaction():
        row = db_conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, kind, source, status, created_at, claimed_at) "
            "VALUES (%s, %s, 'chat', 'user', 'claimed', %s, %s) RETURNING id",
            (agent_id, content, _STAMP, _STAMP),
        ).fetchone()
    assert row is not None and isinstance(row[0], int)
    return row_input_key(row[0], None)


def _switch_harness(
    db_conn: psycopg.Connection,
    agent_id: int,
    *,
    old_harness: Harness,
    new_harness: Harness,
    meiva_home: Path,
    environ: dict[str, str],
) -> None:
    read_extent = extent_reader_at(meiva_home, environ)
    stmts = harness_switch(
        agent_id,
        SwitchFacts(
            new_harness=new_harness.value,
            model=None,
            by="operator",
            message=f"switch {old_harness.value} -> {new_harness.value}",
            leaving=read_extent(agent_id, old_harness.value),
            arriving=read_extent(agent_id, new_harness.value),
        ),
    )
    with db_conn.transaction():
        for query, params in stmts:
            _ = db_conn.execute(query, params)
        _ = db_conn.execute(
            "UPDATE agents_meta SET status='idling', runtime_generation=NULL, runtime_owner=NULL "
            "WHERE id=%s",
            (agent_id,),
        )


async def _seed_missing_middle_epoch_state(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    *,
    home: Path,
    meiva_home: Path,
    workspace: Path,
    environ: dict[str, str],
) -> tuple[int, HostRecordRecovery]:
    registry = FileSessionRegistry(harness_sessions_dir(home=meiva_home))
    recovery = HostRecordRecovery(
        aops_pool,
        event_bus,
        registry,
        home=meiva_home,
        environ=environ,
        machine=_MACHINE,
        rng=SecureRandom(SystemRandom()),
        runtime_owner=uuid4(),
        delivery_mode=UserDeliveryMode.PREFIX,
    )
    agent = create_agent(db_conn)
    agy_session = str(uuid4())
    claude_session = str(uuid4())
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO agents_meta(id,status,machine,harness,birth_config) "
            "VALUES (%s,'idling',%s,'antigravity',jsonb_build_object('user_delivery_mode','prefix'))",
            (agent, _MACHINE),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) "
            "VALUES (%s,0,'antigravity','birth')",
            (agent,),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) "
            "VALUES (%s,0,%s,true)",
            (agent, uuid4()),
        )

    old_cc_key = _insert_claimed_chat(db_conn, agent, "Old historical prompt")
    _append_claude_turn(
        _claude_path(home, workspace, claude_session),
        input_key=old_cc_key,
        input_text="Old historical prompt",
        reply_text="MEIVA_DISPLAY_TO_USER\nPre-switch historical reply",
        turn_tag="hist",
    )
    registry.save(
        SessionRecord(agent, claude_session, str(workspace), "claude", "", "", "claude_code", 10)
    )

    _ = insert(db_conn, agent)
    inc0 = await admit_hosted_runtime(
        aops_pool, agent, _MACHINE, uuid4(), db=database, home=meiva_home
    )
    assert inc0 is not None
    assert await recovery.before_turn(inc0, Harness.ANTIGRAVITY)
    k0 = _insert_claimed_chat(db_conn, agent, "Epoch 0 first")
    registry.save(
        SessionRecord(agent, agy_session, str(workspace), "gemini", "", "", "antigravity", 1)
    )
    _append_agy_turn(
        _agy_path(home, agy_session),
        input_key=k0,
        input_text="Epoch 0 first",
        reply_text="MEIVA_DISPLAY_TO_USER\nEpoch 0 reply 1",
    )
    await recovery.recover(inc0)

    k0_tail = _insert_claimed_chat(db_conn, agent, "Epoch 0 switch turn")
    drafts = ExternalDrafts(
        aops_pool, inc0, UserDeliveryMode.PREFIX, lambda _p: None, None, bus=event_bus
    )
    await drafts.observe(TurnStarted("t0-tail", TurnOrigin.INPUT, (k0_tail,), 1), agy_session)
    _append_agy_turn(
        _agy_path(home, agy_session),
        input_key=k0_tail,
        input_text="Epoch 0 switch turn",
        reply_text="MEIVA_DISPLAY_TO_USER\nEpoch 0 tail reply",
    )
    _switch_harness(
        db_conn,
        agent,
        old_harness=Harness.ANTIGRAVITY,
        new_harness=Harness.CLAUDE_CODE,
        meiva_home=meiva_home,
        environ=environ,
    )
    _switch_harness(
        db_conn,
        agent,
        old_harness=Harness.CLAUDE_CODE,
        new_harness=Harness.ANTIGRAVITY,
        meiva_home=meiva_home,
        environ=environ,
    )
    k2 = _insert_claimed_chat(db_conn, agent, "Epoch 2 analysis")
    _append_agy_turn(
        _agy_path(home, agy_session),
        input_key=k2,
        input_text="Epoch 2 analysis",
        reply_text="MEIVA_DISPLAY_TO_USER\nEpoch 2 middle reply",
    )
    _switch_harness(
        db_conn,
        agent,
        old_harness=Harness.ANTIGRAVITY,
        new_harness=Harness.CLAUDE_CODE,
        meiva_home=meiva_home,
        environ=environ,
    )
    k3 = _insert_claimed_chat(db_conn, agent, "Epoch 3 reply")
    _append_claude_turn(
        _claude_path(home, workspace, claude_session),
        input_key=k3,
        input_text="Epoch 3 reply",
        reply_text="MEIVA_DISPLAY_TO_USER\nEpoch 3 latest reply",
        turn_tag="e3",
    )
    assert await settle_hosted_runtime(aops_pool, inc0, bus=event_bus) or True
    return agent, recovery


def _assert_ordered_recovery(db_conn: psycopg.Connection, agent: int) -> None:
    reply_epochs = [
        row[0]
        for row in db_conn.execute(
            "SELECT epoch FROM agent_runtime_events "
            "WHERE agent_id=%s AND kind='reply' AND provenance='provider' ORDER BY seq",
            (agent,),
        ).fetchall()
    ]
    assert reply_epochs == [0, 0, 2, 3]

    pub_epochs = [
        row[0]
        for row in db_conn.execute(
            """
            SELECT e.epoch
            FROM agent_publications p
            JOIN agent_runtime_events e
              ON e.agent_id = p.agent_id AND e.source_key = p.runtime_source_key
            WHERE p.agent_id = %s
            ORDER BY p.id
            """,
            (agent,),
        ).fetchall()
    ]
    assert pub_epochs == [0, 0, 2, 3]

    stream = db_conn.execute(
        "SELECT epoch FROM agent_runtime_streams WHERE agent_id=%s", (agent,)
    ).fetchone()
    assert stream == (3,)
    db_conn.commit()


async def _assert_plan_guards(
    db_conn: psycopg.Connection,
    db_url: str,
    agent: int,
    *,
    meiva_home: Path,
    environ: dict[str, str],
    expected_plan_sha: str,
) -> None:
    missing_plan = await backfill_ended_epoch_binding(
        db_url, agent, 2, home=meiva_home, environ=environ, apply=True
    )
    assert missing_plan.status is BackfillStatus.REFUSED
    assert "--expect-plan" in missing_plan.detail

    wrong_plan = await backfill_ended_epoch_binding(
        db_url,
        agent,
        2,
        home=meiva_home,
        environ=environ,
        apply=True,
        expect_plan="0" * 64,
    )
    assert wrong_plan.status is BackfillStatus.REFUSED
    assert "plan_sha256 mismatch" in wrong_plan.detail
    assert "current_fields=" in wrong_plan.detail

    with db_conn.transaction():
        _ = db_conn.execute("UPDATE agent_runtime_streams SET epoch=1 WHERE agent_id=%s", (agent,))
    drifted_stream = await backfill_ended_epoch_binding(
        db_url,
        agent,
        2,
        home=meiva_home,
        environ=environ,
        apply=True,
        expect_plan=expected_plan_sha,
    )
    assert drifted_stream.status is BackfillStatus.REFUSED
    assert "plan_sha256 mismatch" in drifted_stream.detail
    with db_conn.transaction():
        _ = db_conn.execute("UPDATE agent_runtime_streams SET epoch=0 WHERE agent_id=%s", (agent,))
    assert db_conn.execute(
        "SELECT count(*) FROM runtime_record_bindings WHERE agent_id=%s AND epoch=2", (agent,)
    ).fetchone() == (0,)
    db_conn.commit()


async def _assert_non_target_epochs(
    db_url: str, agent: int, *, meiva_home: Path, environ: dict[str, str]
) -> None:
    empty = await backfill_ended_epoch_binding(
        db_url, agent, 1, home=meiva_home, environ=environ, apply=False
    )
    assert empty.status is BackfillStatus.REFUSED
    assert "no record bytes" in empty.detail

    still_open = await backfill_ended_epoch_binding(
        db_url, agent, 3, home=meiva_home, environ=environ, apply=False
    )
    assert still_open.status is BackfillStatus.REFUSED
    assert "not ended" in still_open.detail

    already = await backfill_ended_epoch_binding(
        db_url, agent, 0, home=meiva_home, environ=environ, apply=False
    )
    assert already.status is BackfillStatus.ALREADY_BOUND


async def test_backfill_ended_epoch_binding_recovers_middle_epoch_in_order(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    db_url: str,
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    meiva_home = tmp_path / "meiva"
    workspace = tmp_path / "ws"
    home.mkdir()
    meiva_home.mkdir()
    workspace.mkdir()
    environ = {"HOME": str(home)}

    agent, recovery = await _seed_missing_middle_epoch_state(
        db_conn,
        aops_pool,
        database,
        event_bus,
        home=home,
        meiva_home=meiva_home,
        workspace=workspace,
        environ=environ,
    )
    await _assert_non_target_epochs(db_url, agent, meiva_home=meiva_home, environ=environ)

    estimate_before = await estimate_backlog_publications(
        db_url, home=meiva_home, environ=environ, machine=_MACHINE
    )
    assert estimate_before.total_publications == 3
    assert {
        (row.agent_id, row.epoch, row.category, row.original_date, row.new_publications)
        for row in estimate_before.rows
    } == {
        (agent, 0, "ended_binding_tail", "2026-12-04", 1),
        (agent, 2, "ended_unbound_epoch", "2026-12-04", 1),
        (agent, 3, "open_unbound_epoch", "2026-12-04", 1),
    }

    dry = await backfill_ended_epoch_binding(
        db_url, agent, 2, home=meiva_home, environ=environ, apply=False
    )
    assert dry.status is BackfillStatus.DRY_RUN_OK and dry.plan is not None
    assert len(dry.plan.range_content_sha256) == 64
    assert len(dry.plan.plan_sha256) == 64
    assert db_conn.execute(
        "SELECT count(*) FROM runtime_record_bindings WHERE agent_id=%s AND epoch=2", (agent,)
    ).fetchone() == (0,)
    db_conn.commit()

    await _assert_plan_guards(
        db_conn,
        db_url,
        agent,
        meiva_home=meiva_home,
        environ=environ,
        expected_plan_sha=dry.plan.plan_sha256,
    )

    applied = await backfill_ended_epoch_binding(
        db_url,
        agent,
        2,
        home=meiva_home,
        environ=environ,
        apply=True,
        expect_plan=dry.plan.plan_sha256,
    )
    assert applied.status is BackfillStatus.APPLIED
    repeat = await backfill_ended_epoch_binding(
        db_url,
        agent,
        2,
        home=meiva_home,
        environ=environ,
        apply=True,
        expect_plan=dry.plan.plan_sha256,
    )
    assert repeat.status is BackfillStatus.ALREADY_BOUND

    _ = db_conn.execute(
        "UPDATE runtime_record_bindings SET next_check_at='-infinity' WHERE agent_id=%s", (agent,)
    )
    db_conn.commit()
    await recovery.recover_once()

    clock = Clock(ClockConfig("UTC", "UTC", False), timers=SYSTEM_TIMERS)
    with database.pool(min_size=1, max_size=1) as sync_pool:
        _ = await reconcile_effects(
            aops_pool,
            agent,
            EffectKind.PUBLICATION,
            publication_settler(sync_pool, clock, event_bus),
        )

    _assert_ordered_recovery(db_conn, agent)

    estimate_after = await estimate_backlog_publications(
        db_url, home=meiva_home, environ=environ, machine=_MACHINE
    )
    assert estimate_after.total_publications == 0


async def test_backfill_plan_sha256_detects_range_content_change(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    db_url: str,
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    meiva_home = tmp_path / "meiva"
    workspace = tmp_path / "ws"
    home.mkdir()
    meiva_home.mkdir()
    workspace.mkdir()
    environ = {"HOME": str(home)}

    agent, _ = await _seed_missing_middle_epoch_state(
        db_conn,
        aops_pool,
        database,
        event_bus,
        home=home,
        meiva_home=meiva_home,
        workspace=workspace,
        environ=environ,
    )
    dry = await backfill_ended_epoch_binding(
        db_url, agent, 2, home=meiva_home, environ=environ, apply=False
    )
    assert dry.status is BackfillStatus.DRY_RUN_OK and dry.plan is not None
    record_path = dry.plan.source.path
    raw = bytearray(record_path.read_bytes())
    target_idx = raw.index(b"Epoch 2 middle reply")
    raw[target_idx] = ord("X")
    _ = record_path.write_bytes(bytes(raw))

    refused = await backfill_ended_epoch_binding(
        db_url,
        agent,
        2,
        home=meiva_home,
        environ=environ,
        apply=True,
        expect_plan=dry.plan.plan_sha256,
    )
    assert refused.status is BackfillStatus.REFUSED
    assert "plan_sha256 mismatch" in refused.detail
    assert refused.plan is not None
    assert refused.plan.range_content_sha256 != dry.plan.range_content_sha256
    assert db_conn.execute(
        "SELECT count(*) FROM runtime_record_bindings WHERE agent_id=%s AND epoch=2", (agent,)
    ).fetchone() == (0,)
    db_conn.commit()
