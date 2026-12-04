from __future__ import annotations

from itertools import pairwise
from json import dumps
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime, settle_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from base.agents.epochs.extent import extent_reader_at
from base.agents.epochs.model import RecordExtent
from base.agents.epochs.write import SwitchFacts, harness_switch
from base.agents.history.transcript_timeline.record.harness import wire_id
from base.agents.inbox.rows import list_pending_inbounds
from base.agents.messages.inbound import EXTERNAL_TIMELINE_PENDING
from base.api_contracts.agent_contract import Harness
from base.db import Database
from base.events.live.bus import EventBus
from base.lm.harness.antigravity.transcript.input_store import (
    inputs_path,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.registry import SessionRecord
from base.log import logger
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    bindings_for,
    due_bindings,
)
from services.agent_runner.agent_host.scheduling.record_recovery.store import StaleSourceError
from services.agent_runner.agent_host.tests.history.harness_switch.switch_recovery_support import (
    MACHINE,
    STAMP,
    SwitchEnv,
    agy_path,
    append_agy_turn,
    append_claude_turn,
    claude_path,
    create_stream_agent,
    insert_claimed_chat,
)


async def test_t1_same_file_return_a_b_a_seals_prior_and_keeps_bodies_available(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)

    inc0, emitted0 = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e0", reply_body="Agy epoch 0"
    )
    assert emitted0 and inc0.write_lease is not None and inc0.write_lease.epoch == 0
    env.assert_epoch_sealed(
        agent,
        expected_epoch=0,
        expected_replies_in_epoch=1,
        expected_pubs=((0, "Agy epoch 0"),),
    )

    await env.apply_switch(agent, Harness.CLAUDE_CODE)
    inc1, emitted1 = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="e1", reply_body="Claude epoch 1"
    )
    assert emitted1 and inc1.write_lease is not None and inc1.write_lease.epoch == 1
    env.assert_epoch_sealed(
        agent,
        expected_epoch=1,
        expected_replies_in_epoch=1,
        expected_pubs=((0, "Agy epoch 0"), (1, "Claude epoch 1")),
    )

    await env.apply_switch(agent, Harness.ANTIGRAVITY)
    e2_start_row = db_conn.execute(
        "SELECT source_start FROM agent_harness_epochs WHERE agent_id=%s AND seq=2", (agent,)
    ).fetchone()
    assert e2_start_row is not None and isinstance(e2_start_row[0], int)
    e2_source_start = e2_start_row[0]
    db_conn.commit()

    inc2, emitted2 = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e2", reply_body="Agy epoch 2 return"
    )
    assert emitted2 and inc2.write_lease is not None and inc2.write_lease.epoch == 2
    env.assert_epoch_sealed(
        agent,
        expected_epoch=2,
        expected_replies_in_epoch=1,
        expected_pubs=((0, "Agy epoch 0"), (1, "Claude epoch 1"), (2, "Agy epoch 2 return")),
    )

    states = db_conn.execute(
        "SELECT epoch, state, interest FROM runtime_record_bindings "
        "WHERE agent_id=%s ORDER BY epoch",
        (agent,),
    ).fetchall()
    assert states == [(0, "sealed", False), (1, "sealed", False), (2, "active", True)]

    e0_wms = db_conn.execute(
        "SELECT source_kind, complete_position, range_end FROM runtime_source_watermarks w "
        "JOIN runtime_record_bindings b USING (binding_id) "
        "WHERE b.agent_id=%s AND b.epoch=0 ORDER BY source_kind",
        (agent,),
    ).fetchall()
    assert len(e0_wms) == 3
    assert all(row[2] is not None and row[2] >= row[1] for row in e0_wms)

    e2_wm = db_conn.execute(
        "SELECT epoch_start FROM runtime_source_watermarks w "
        "JOIN runtime_record_bindings b USING (binding_id) "
        "WHERE b.agent_id=%s AND b.epoch=2 AND w.source_kind='record'",
        (agent,),
    ).fetchone()
    assert e2_wm == (e2_source_start,)
    db_conn.commit()

    due = await due_bindings(aops_pool, MACHINE, limit=64, interval_s=1.0)
    assert all(b.epoch == 2 for b in due if b.agent_id == agent)
    async with aops_pool.connection() as conn:
        active_bindings = await bindings_for(conn, agent, MACHINE)
    assert [b.epoch for b in active_bindings] == [2]


async def test_t2_five_epoch_a_b_a_b_a_no_duplicate_sealed_bytes(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)
    sequence = (
        (0, Harness.ANTIGRAVITY, "Agy epoch 0"),
        (1, Harness.CLAUDE_CODE, "Claude epoch 1"),
        (2, Harness.ANTIGRAVITY, "Agy epoch 2"),
        (3, Harness.CLAUDE_CODE, "Claude epoch 3"),
        (4, Harness.ANTIGRAVITY, "Agy epoch 4"),
    )
    expected_pubs: list[tuple[int, str]] = []
    prev_harness: Harness | None = None
    for epoch, harness, body in sequence:
        if prev_harness is not None:
            await env.apply_switch(agent, harness)
        inc, emitted = await env.run_visible_turn(
            agent, harness, turn_tag=f"e{epoch}", reply_body=body
        )
        assert emitted and inc.write_lease is not None and inc.write_lease.epoch == epoch
        expected_pubs.append((epoch, body))
        env.assert_epoch_sealed(
            agent,
            expected_epoch=epoch,
            expected_replies_in_epoch=1,
            expected_pubs=tuple(expected_pubs),
        )
        prev_harness = harness

    binding_rows = db_conn.execute(
        "SELECT b.epoch, b.harness, b.state, b.interest, w.epoch_start, w.complete_position, w.range_end "
        "FROM runtime_record_bindings b "
        "JOIN runtime_source_watermarks w ON w.binding_id=b.binding_id AND w.source_kind='record' "
        "WHERE b.agent_id=%s ORDER BY b.epoch",
        (agent,),
    ).fetchall()
    assert [(r[0], r[2], r[3]) for r in binding_rows] == [
        (0, "sealed", False),
        (1, "sealed", False),
        (2, "sealed", False),
        (3, "sealed", False),
        (4, "active", True),
    ]
    for harness_name in ("antigravity", "claude_code"):
        same = [r for r in binding_rows if r[1] == harness_name]
        for earlier, later in pairwise(same):
            assert earlier[6] is not None and earlier[6] <= later[4]
    db_conn.commit()


def _seed_405_isomorphic_db(
    db_conn: psycopg.Connection,
    agent: int,
    *,
    agy_session: str,
    claude_session: str,
    e0_end: int,
    e2_end: int,
    claude_start: int,
    pending_inbound_id: int,
    handback_inbound_id: int,
) -> None:
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE runtime_source_watermarks w SET pending_refs=%s "
            "FROM runtime_record_bindings b "
            "WHERE w.binding_id=b.binding_id AND b.agent_id=%s AND b.epoch=0 "
            "AND w.source_kind='input_ledger'",
            (
                [
                    f"ledger:100:{'a' * 64}:sent:inbound-{pending_inbound_id}",
                    f"ledger:200:{'b' * 64}:sent:inbound-{handback_inbound_id}-handback-1",
                ],
                agent,
            ),
        )
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET ended_at=clock_timestamp(), source_end=%s "
            "WHERE agent_id=%s AND seq=0",
            (e0_end, agent),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs "
            "(agent_id,seq,harness,session_id,source_start,source_end,ended_at,switched_by) "
            "VALUES (%s,1,'claude_code',%s,%s,%s,clock_timestamp(),'user')",
            (agent, claude_session, claude_start, claude_start),
        )
        _ = db_conn.execute(
            "INSERT INTO runtime_record_bindings "
            "(binding_id,agent_id,epoch,session_id,harness,machine,placement_revision,"
            "process_generation,state,interest) "
            "VALUES (%s,%s,1,NULL,'claude_code',%s,0,1,'launch_pending',FALSE)",
            (uuid4(), agent, MACHINE),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs "
            "(agent_id,seq,harness,session_id,source_start,source_end,ended_at,switched_by) "
            "VALUES (%s,2,'antigravity',%s,%s,%s,clock_timestamp(),'user')",
            (agent, agy_session, e0_end, e2_end),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs "
            "(agent_id,seq,harness,session_id,source_start,switched_by) "
            "VALUES (%s,3,'claude_code',%s,%s,'user')",
            (agent, claude_session, claude_start),
        )
        _ = db_conn.execute(
            "UPDATE agents_meta SET harness='claude_code', status='idling', "
            "runtime_generation=NULL, runtime_owner=NULL WHERE id=%s",
            (agent,),
        )


def _insert_pending_done_inbound(db_conn: psycopg.Connection, agent: int, content: str) -> int:
    with db_conn.transaction():
        row = db_conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, kind, source, status, payload, created_at) "
            "VALUES (%s, %s, 'chat', 'user', 'done', jsonb_build_object(%s::text, true), %s) RETURNING id",
            (agent, content, EXTERNAL_TIMELINE_PENDING, STAMP),
        ).fetchone()
    assert row is not None and isinstance(row[0], int)
    return row[0]


async def _prepare_405_isomorphic_agent(
    env: SwitchEnv, db_conn: psycopg.Connection
) -> tuple[int, int, int, int, int]:
    agent = create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)
    _, _ = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e0-base", reply_body="Epoch 0 baseline"
    )
    e0_committed_row = db_conn.execute(
        "SELECT w.complete_position FROM runtime_source_watermarks w "
        "JOIN runtime_record_bindings b USING (binding_id) "
        "WHERE b.agent_id=%s AND b.epoch=0 AND w.source_kind='record'",
        (agent,),
    ).fetchone()
    assert e0_committed_row is not None and isinstance(e0_committed_row[0], int)
    e0_committed = e0_committed_row[0]

    pending_id = _insert_pending_done_inbound(db_conn, agent, "Unconfirmed switch prompt")
    handback_id = _insert_pending_done_inbound(db_conn, agent, "Handback switch prompt")
    agy_file = agy_path(env.home, env.agy_session)
    record_sent_input(
        inputs_path(agy_file),
        key=f"inbound-{pending_id}",
        min_offset=e0_committed,
        text_sha256=text_sha256("Unconfirmed switch prompt"),
        image_count=0,
    )
    append_agy_turn(
        agy_file,
        input_key=f"inbound-{pending_id}",
        input_text="Unconfirmed switch prompt",
        reply_text="MEIVA_DISPLAY_TO_USER\nEpoch 0 unsealed tail",
    )
    e0_end = agy_file.stat().st_size

    pre_claude_key = insert_claimed_chat(db_conn, agent, "Pre-existing Claude")
    claude_file = claude_path(env.home, env.workspace, env.claude_session)
    append_claude_turn(
        claude_file,
        input_key=pre_claude_key,
        input_text="Pre-existing Claude",
        reply_text="MEIVA_DISPLAY_TO_USER\nPre-existing Claude historical",
        turn_tag="pre-claude",
    )
    claude_start = claude_file.stat().st_size
    env.registry.save(
        SessionRecord(
            agent,
            env.claude_session,
            str(env.workspace),
            "claude-fable-5-2",
            "2026-12-01T00:00:00+00:00",
            "2026-12-01T00:00:00+00:00",
            "claude_code",
            48,
        )
    )

    e2_key = insert_claimed_chat(db_conn, agent, "Middle epoch 2")
    append_agy_turn(
        agy_file,
        input_key=e2_key,
        input_text="Middle epoch 2",
        reply_text="MEIVA_DISPLAY_TO_USER\nMiddle epoch 2 reply",
    )
    e2_end = agy_file.stat().st_size

    _seed_405_isomorphic_db(
        db_conn,
        agent,
        agy_session=env.agy_session,
        claude_session=env.claude_session,
        e0_end=e0_end,
        e2_end=e2_end,
        claude_start=claude_start,
        pending_inbound_id=pending_id,
        handback_inbound_id=handback_id,
    )
    pending_now = [row.id for row in list_pending_inbounds(db_conn, agent)]
    assert pending_id in pending_now and handback_id in pending_now
    db_conn.commit()
    return agent, e0_committed, e2_end, pending_id, handback_id


async def test_t3_incident_405_isomorphic_seals_prior_clears_pending_and_skips_unprocessed(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent, e0_committed, e2_end, pending_id, handback_id = await _prepare_405_isomorphic_agent(
        env, db_conn
    )

    warnings_e3: list[str] = []
    infos_e3: list[str] = []
    sink = logger.add(warnings_e3.append, level="WARNING", format="{level.name}:{message}")
    sink_info = logger.add(infos_e3.append, level="INFO", format="{level.name}:{message}")
    try:
        await env.close_legacy_prior(agent, 3)
        inc3, _ = await env.run_visible_turn(
            agent, Harness.CLAUDE_CODE, turn_tag="e3-live", reply_body="Epoch 3 online reply"
        )
    finally:
        logger.remove(sink)
        logger.remove(sink_info)
    assert inc3.write_lease is not None and inc3.write_lease.epoch == 3
    assert any(
        msg.startswith("WARNING:")
        and f"agent {agent}" in msg
        and f"[{e0_committed}, {e2_end})" in msg
        for msg in warnings_e3
    )
    assert any(
        msg.startswith("INFO:")
        and f"agent {agent}" in msg
        and "cleared external_timeline_pending" in msg
        for msg in infos_e3
    )
    assert any(
        msg.startswith("INFO:")
        and f"agent {agent}" in msg
        and "skipped ended unbound epochs" in msg
        and "epoch=2" in msg
        for msg in infos_e3
    )

    env.assert_epoch_sealed(
        agent,
        expected_epoch=3,
        expected_replies_in_epoch=1,
        expected_pubs=((0, "Epoch 0 baseline"), (3, "Epoch 3 online reply")),
    )
    remaining_pending = [row.id for row in list_pending_inbounds(db_conn, agent)]
    assert pending_id not in remaining_pending and handback_id not in remaining_pending
    still_pending = db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE id = ANY(%s) AND (payload ? %s)",
        ([pending_id, handback_id], EXTERNAL_TIMELINE_PENDING),
    ).fetchone()
    assert still_pending == (0,)
    bindings_e3 = db_conn.execute(
        "SELECT epoch, state, interest FROM runtime_record_bindings "
        "WHERE agent_id=%s ORDER BY epoch",
        (agent,),
    ).fetchall()
    assert bindings_e3 == [
        (0, "sealed", False),
        (1, "compatibility_read_only", False),
        (3, "active", True),
    ]
    e0_record = db_conn.execute(
        "SELECT complete_position, range_end FROM runtime_source_watermarks w "
        "JOIN runtime_record_bindings b USING (binding_id) "
        "WHERE b.agent_id=%s AND b.epoch=0 AND w.source_kind='record'",
        (agent,),
    ).fetchone()
    assert e0_record == (e0_committed, e0_committed)
    db_conn.commit()

    quiet_warnings: list[str] = []
    sink_q = logger.add(quiet_warnings.append, level="WARNING", format="{message}")
    try:
        await env.recovery.recover_once()
    finally:
        logger.remove(sink_q)
    assert quiet_warnings == []

    env.switch(agent, Harness.CLAUDE_CODE, Harness.ANTIGRAVITY)
    await env.close_legacy_prior(agent, 4)
    warnings_e4: list[str] = []
    sink4 = logger.add(warnings_e4.append, level="WARNING", format="{message}")
    try:
        inc4, _ = await env.run_visible_turn(
            agent, Harness.ANTIGRAVITY, turn_tag="e4-ret", reply_body="Epoch 4 return to X"
        )
    finally:
        logger.remove(sink4)
    assert inc4.write_lease is not None and inc4.write_lease.epoch == 4
    assert any(
        f"agent {agent}" in msg and f"[{e0_committed}, {e2_end})" in msg for msg in warnings_e4
    )
    e4_wm = db_conn.execute(
        "SELECT epoch_start FROM runtime_source_watermarks w "
        "JOIN runtime_record_bindings b USING (binding_id) "
        "WHERE b.agent_id=%s AND b.epoch=4 AND w.source_kind='record'",
        (agent,),
    ).fetchone()
    assert e4_wm == (e2_end,)
    db_conn.commit()
    env.assert_epoch_sealed(
        agent,
        expected_epoch=4,
        expected_replies_in_epoch=1,
        expected_pubs=(
            (0, "Epoch 0 baseline"),
            (3, "Epoch 3 online reply"),
            (4, "Epoch 4 return to X"),
        ),
    )


@pytest.mark.parametrize(
    "origin",
    ["birth_epoch", "first_switch_to_new_harness", "after_prior_failed_activation"],
)
async def test_t4_fresh_session_with_failed_reserve_seals_and_publishes_first_turn(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    origin: str,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    if origin == "birth_epoch":
        agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
        expected_epoch = 0
    elif origin == "first_switch_to_new_harness":
        agent = create_stream_agent(db_conn, harness=Harness.MEIVA)
        env.switch(agent, Harness.MEIVA, Harness.CLAUDE_CODE)
        expected_epoch = 1
    else:
        agent = create_stream_agent(db_conn, harness=Harness.MEIVA)
        env.switch(agent, Harness.MEIVA, Harness.CLAUDE_CODE)
        await env.run_failed_activation(agent, Harness.CLAUDE_CODE)
        env.switch(agent, Harness.CLAUDE_CODE, Harness.MEIVA)
        env.switch(agent, Harness.MEIVA, Harness.CLAUDE_CODE)
        expected_epoch = 3

    original_reserve = env.recovery._launches.reserve
    env.recovery._launches.reserve = AsyncMock(
        side_effect=StaleSourceError("transient reserve failure")
    )
    warnings: list[str] = []
    sink = logger.add(warnings.append, level="WARNING", format="{message}")
    try:
        inc, _ = await env.run_visible_turn(
            agent,
            Harness.CLAUDE_CODE,
            turn_tag="t4-first",
            reply_body="First turn must not be lost",
        )
    finally:
        logger.remove(sink)
        env.recovery._launches.reserve = original_reserve

    assert inc.write_lease is not None and inc.write_lease.epoch == expected_epoch
    assert any(
        f"agent {agent}" in msg and "record launch reserve failed" in msg for msg in warnings
    )
    env.assert_epoch_sealed(
        agent,
        expected_epoch=expected_epoch,
        expected_replies_in_epoch=1,
        expected_pubs=((expected_epoch, "First turn must not be lost"),),
    )


def _apply_switch_with_arriving(
    db_conn: psycopg.Connection,
    agent: int,
    new_harness: Harness,
    arriving: RecordExtent | None,
) -> None:
    stmts = harness_switch(
        agent,
        SwitchFacts(
            new_harness=new_harness.value,
            model=None,
            by="operator",
            message="switch without byte start",
            leaving=None,
            arriving=arriving,
        ),
    )
    with db_conn.transaction():
        for query, params in stmts:
            _ = db_conn.execute(query, params)
        _ = db_conn.execute(
            "UPDATE agents_meta SET status='idling', runtime_generation=NULL, "
            "runtime_owner=NULL WHERE id=%s",
            (agent,),
        )


def _switch_back_without_source_start(
    env: SwitchEnv, db_conn: psycopg.Connection, agent: int, cl_file: Path, cause: str
) -> None:
    if cause == "compressed_only":
        codex_session = str(uuid4())
        zst_path = (
            env.home
            / ".codex"
            / "sessions"
            / "2026"
            / "12"
            / "04"
            / f"rollout-{codex_session}.jsonl.zst"
        )
        zst_path.parent.mkdir(parents=True, exist_ok=True)
        _ = zst_path.write_bytes(b"zstd-placeholder")
        env.registry.save(
            SessionRecord(agent, codex_session, str(env.workspace), "codex", "", "", "codex", 1)
        )
        arriving = extent_reader_at(env.meiva_home, env.environ)(agent, Harness.CODEX.value)
        assert arriving is None
        _apply_switch_with_arriving(db_conn, agent, Harness.CLAUDE_CODE, arriving)
        return
    if cause == "extent_read_error":
        reader_fn = extent_reader_at(env.meiva_home, env.environ)
        orig_mode = cl_file.parent.stat().st_mode
        cl_file.parent.chmod(0)
        try:
            arriving = reader_fn(agent, Harness.CLAUDE_CODE.value)
        finally:
            cl_file.parent.chmod(orig_mode)
        assert arriving is None
        _apply_switch_with_arriving(db_conn, agent, Harness.CLAUDE_CODE, arriving)
        return
    env.switch(agent, Harness.MEIVA, Harness.CLAUDE_CODE, use_extent_reader=False)


def _encoded_partial_claude_turn(input_key: str) -> tuple[bytes, bytes]:
    user_line = (
        dumps(
            {
                "type": "user",
                "uuid": wire_id("claude_code", input_key),
                "timestamp": STAMP,
                "promptId": "prompt-partial",
                "message": {"role": "user", "content": "New prompt after partial"},
            }
        )
        + "\n"
    ).encode("utf-8")
    reply_line = (
        dumps(
            {
                "type": "assistant",
                "uuid": "asst-partial",
                "timestamp": STAMP,
                "apiBlockIndex": 0,
                "message": {
                    "id": "msg-partial",
                    "role": "assistant",
                    "model": "claude-fable-5-2",
                    "content": [
                        {"type": "text", "text": "MEIVA_DISPLAY_TO_USER\nCompleted partial reply"}
                    ],
                },
            }
        )
        + "\n"
    ).encode("utf-8")
    return user_line, reply_line


@pytest.mark.parametrize(
    "cause",
    ["compressed_only", "extent_read_error", "no_extent_reader"],
)
async def test_t6_existing_session_unknown_source_start_starts_at_complete_eof(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    cause: str,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    cl_file = claude_path(env.home, env.workspace, env.claude_session)
    old_key = insert_claimed_chat(db_conn, agent, "Old historical prompt")
    append_claude_turn(
        cl_file,
        input_key=old_key,
        input_text="Old historical prompt",
        reply_text="MEIVA_DISPLAY_TO_USER\nHistorical reply must not publish",
        turn_tag="hist-old",
    )
    complete_eof = cl_file.stat().st_size
    env.registry.save(
        SessionRecord(
            agent,
            env.claude_session,
            str(env.workspace),
            "claude",
            "2026-12-01T00:00:00+00:00",
            "2026-12-01T00:00:00+00:00",
            "claude_code",
            3,
        )
    )

    env.switch(agent, Harness.CLAUDE_CODE, Harness.MEIVA)
    _switch_back_without_source_start(env, db_conn, agent, cl_file, cause)
    await env.close_legacy_prior(agent, 2)

    next_key = insert_claimed_chat(db_conn, agent, "New prompt after partial")
    next_user, next_reply = _encoded_partial_claude_turn(next_key)
    split_at = len(next_user) // 2
    with cl_file.open("ab") as handle:
        _ = handle.write(next_user[:split_at])

    warnings: list[str] = []
    sink = logger.add(warnings.append, level="WARNING", format="{message}")
    try:
        await env.recovery.recover_once()
    finally:
        logger.remove(sink)
    assert any(
        f"agent {agent}" in msg
        and f"starting at current EOF={complete_eof}" in msg
        and f"[0, {complete_eof})" in msg
        for msg in warnings
    )
    await env.settle_publications(agent)
    assert env.read_publications_via_prod_reader(agent) == []

    wm = db_conn.execute(
        "SELECT epoch_start, complete_position FROM runtime_source_watermarks w "
        "JOIN runtime_record_bindings b USING (binding_id) "
        "WHERE b.agent_id=%s AND b.epoch=2 AND w.source_kind='record'",
        (agent,),
    ).fetchone()
    assert wm == (complete_eof, complete_eof)
    db_conn.commit()

    with cl_file.open("ab") as handle:
        _ = handle.write(next_user[split_at:] + next_reply)
    _ = insert(db_conn, agent)
    inc = await admit_hosted_runtime(
        aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc is not None
    await env.recovery.recover(inc)
    assert await settle_hosted_runtime(aops_pool, inc, bus=event_bus)
    await env.settle_publications(agent)
    env.assert_epoch_sealed(
        agent,
        expected_epoch=2,
        expected_replies_in_epoch=1,
        expected_pubs=((2, "Completed partial reply"),),
    )
