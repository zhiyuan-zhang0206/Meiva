from __future__ import annotations

from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db import Database
from base.events.live.bus import EventBus
from base.lm.harness import TurnOrigin, TurnStarted
from base.lm.harness.registry import SessionRecord
from base.log import logger
from services.agent_runner.agent_host.tests.history.harness_switch.switch_recovery_support import (
    MACHINE,
    SwitchEnv,
    agy_path,
    append_agy_turn,
    append_claude_turn,
    claude_path,
    create_stream_agent,
    insert_claimed_chat,
)
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts


async def test_harness_switch_a_b_a_b_a_three_returns_seals_exact_publications(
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
        (4, Harness.ANTIGRAVITY, "Agy epoch 4 third return"),
    )
    seen_bodies: list[str] = []
    prev_harness: Harness | None = None
    for epoch, harness, body in sequence:
        if prev_harness is not None:
            env.switch(agent, prev_harness, harness)
        inc, emitted = await env.run_visible_turn(
            agent, harness, turn_tag=f"e{epoch}", reply_body=body
        )
        assert emitted and inc.write_lease is not None and inc.write_lease.epoch == epoch
        seen_bodies.append(body)
        env.assert_epoch_sealed(
            agent,
            expected_epoch=epoch,
            expected_replies_in_epoch=1,
            expected_pub_bodies=tuple(seen_bodies),
        )
        prev_harness = harness


@pytest.mark.parametrize("preseed_historical_b", [True, False], ids=["existing-session", "fresh-b"])
async def test_harness_switch_after_failed_activation_retires_launch_and_seals(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    preseed_historical_b: bool,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)

    if preseed_historical_b:
        pre_key = insert_claimed_chat(db_conn, agent, "Old pre-switch prompt")
        append_claude_turn(
            claude_path(env.home, env.workspace, env.claude_session),
            input_key=pre_key,
            input_text="Old pre-switch prompt",
            reply_text="MEIVA_DISPLAY_TO_USER\nHistorical pre-switch reply",
            turn_tag="legacy-pre",
        )
        env.registry.save(
            SessionRecord(
                agent,
                env.claude_session,
                str(env.workspace),
                "claude-opus",
                "",
                "",
                "claude_code",
                5,
            )
        )

    _, emitted0 = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e0", reply_body="Agy epoch 0"
    )
    assert emitted0
    env.assert_epoch_sealed(
        agent,
        expected_epoch=0,
        expected_replies_in_epoch=1,
        expected_pub_bodies=("Agy epoch 0",),
    )

    env.switch(agent, Harness.ANTIGRAVITY, Harness.CLAUDE_CODE)
    await env.run_failed_activation(agent, Harness.CLAUDE_CODE)

    env.switch(agent, Harness.CLAUDE_CODE, Harness.ANTIGRAVITY)
    inc2, emitted2 = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e2", reply_body="Agy epoch 2 after failed B"
    )
    assert emitted2 and inc2.write_lease is not None and inc2.write_lease.epoch == 2
    env.assert_epoch_sealed(
        agent,
        expected_epoch=2,
        expected_replies_in_epoch=1,
        expected_pub_bodies=("Agy epoch 0", "Agy epoch 2 after failed B"),
    )
    if not preseed_historical_b:
        e1_binding = db_conn.execute(
            "SELECT state, interest FROM runtime_record_bindings WHERE agent_id=%s AND epoch=1",
            (agent,),
        ).fetchone()
        assert e1_binding == ("compatibility_read_only", False)
        db_conn.commit()

    env.switch(agent, Harness.ANTIGRAVITY, Harness.CLAUDE_CODE)
    inc3, emitted3 = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="e3", reply_body="Claude epoch 3"
    )
    assert emitted3 and inc3.write_lease is not None and inc3.write_lease.epoch == 3
    env.assert_epoch_sealed(
        agent,
        expected_epoch=3,
        expected_replies_in_epoch=1,
        expected_pub_bodies=("Agy epoch 0", "Agy epoch 2 after failed B", "Claude epoch 3"),
    )


async def test_same_session_file_return_absorbs_visible_reply_in_gap(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)

    _, emitted0 = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="e0", reply_body="Claude epoch 0"
    )
    assert emitted0
    env.assert_epoch_sealed(
        agent,
        expected_epoch=0,
        expected_replies_in_epoch=1,
        expected_pub_bodies=("Claude epoch 0",),
    )

    env.switch(agent, Harness.CLAUDE_CODE, Harness.ANTIGRAVITY)
    _, emitted1 = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e1", reply_body="Agy epoch 1"
    )
    assert emitted1
    env.assert_epoch_sealed(
        agent,
        expected_epoch=1,
        expected_replies_in_epoch=1,
        expected_pub_bodies=("Claude epoch 0", "Agy epoch 1"),
    )

    gap_key = insert_claimed_chat(db_conn, agent, "Late gap prompt")
    append_claude_turn(
        claude_path(env.home, env.workspace, env.claude_session),
        input_key=gap_key,
        input_text="Late gap prompt",
        reply_text="MEIVA_DISPLAY_TO_USER\nLate gap reply",
        turn_tag="gap-late",
    )

    env.switch(agent, Harness.ANTIGRAVITY, Harness.CLAUDE_CODE)
    inc2, emitted2 = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="e2", reply_body="Claude epoch 2 after gap"
    )
    assert emitted2 and inc2.write_lease is not None and inc2.write_lease.epoch == 2
    env.assert_epoch_sealed(
        agent,
        expected_epoch=2,
        expected_replies_in_epoch=2,
        expected_pub_bodies=(
            "Claude epoch 0",
            "Agy epoch 1",
            "Late gap reply",
            "Claude epoch 2 after gap",
        ),
    )


async def test_in_flight_turn_at_switch_and_return_hop_seals_tails_and_warns_on_finish(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)

    _, _ = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e0-t1", reply_body="First reply"
    )
    env.assert_epoch_sealed(
        agent,
        expected_epoch=0,
        expected_replies_in_epoch=1,
        expected_pub_bodies=("First reply",),
    )

    _ = insert(db_conn, agent)
    inc0 = await admit_hosted_runtime(
        aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc0 is not None
    assert await env.recovery.before_turn(inc0, Harness.ANTIGRAVITY)
    input_key = insert_claimed_chat(db_conn, agent, "Switch yourself to Claude")
    drafts = ExternalDrafts(
        aops_pool, inc0, UserDeliveryMode.PREFIX, lambda _payload: None, None, bus=event_bus
    )
    await drafts.observe(
        TurnStarted("live-switch", TurnOrigin.INPUT, (input_key,), 1), env.agy_session
    )
    append_agy_turn(
        agy_path(env.home, env.agy_session),
        input_key=input_key,
        input_text="Switch yourself to Claude",
        reply_text="MEIVA_DISPLAY_TO_USER\nSwitching now",
    )
    env.switch(agent, Harness.ANTIGRAVITY, Harness.CLAUDE_CODE)

    warnings: list[str] = []
    sink_id = logger.add(warnings.append, level="WARNING", format="{message}")
    try:
        await drafts.finish(force=True)
    finally:
        logger.remove(sink_id)
    assert any("External timeline turn end deferred" in msg for msg in warnings)

    _ = db_conn.execute(
        "UPDATE runtime_record_bindings SET next_check_at='-infinity' WHERE agent_id=%s", (agent,)
    )
    db_conn.commit()
    await env.recovery.recover_once()
    await env.settle_publications(agent)
    env.assert_epoch_sealed(
        agent,
        expected_epoch=0,
        expected_replies_in_epoch=2,
        expected_pub_bodies=("First reply", "Switching now"),
    )

    _, _ = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="e1-b", reply_body="Claude middle reply"
    )
    env.switch(agent, Harness.CLAUDE_CODE, Harness.ANTIGRAVITY)
    _, _ = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e2-ret", reply_body="Agy return reply"
    )

    _ = insert(db_conn, agent)
    inc2 = await admit_hosted_runtime(
        aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc2 is not None
    assert await env.recovery.before_turn(inc2, Harness.ANTIGRAVITY)
    ret_key = insert_claimed_chat(db_conn, agent, "Switch back again")
    ret_drafts = ExternalDrafts(
        aops_pool, inc2, UserDeliveryMode.PREFIX, lambda _payload: None, None, bus=event_bus
    )
    await ret_drafts.observe(
        TurnStarted("live-ret-switch", TurnOrigin.INPUT, (ret_key,), 2), env.agy_session
    )
    append_agy_turn(
        agy_path(env.home, env.agy_session),
        input_key=ret_key,
        input_text="Switch back again",
        reply_text="MEIVA_DISPLAY_TO_USER\nReturn hop tail reply",
    )
    env.switch(agent, Harness.ANTIGRAVITY, Harness.CLAUDE_CODE)
    await ret_drafts.finish(force=True)

    _, _ = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="e3-final", reply_body="Claude final reply"
    )
    env.assert_epoch_sealed(
        agent,
        expected_epoch=3,
        expected_replies_in_epoch=1,
        expected_pub_bodies=(
            "First reply",
            "Switching now",
            "Claude middle reply",
            "Agy return reply",
            "Return hop tail reply",
            "Claude final reply",
        ),
    )


async def test_late_prior_epoch_tail_seal_never_rewinds_stream_epoch_or_context(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)

    _, _ = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e0-t1", reply_body="Agy initial"
    )
    e0_ctx_row = db_conn.execute(
        "SELECT context_id FROM agent_runtime_streams WHERE agent_id=%s", (agent,)
    ).fetchone()
    assert e0_ctx_row is not None and isinstance(e0_ctx_row[0], UUID)
    e0_ctx = e0_ctx_row[0]

    tail_key = insert_claimed_chat(db_conn, agent, "Late tail prompt")
    agy_file = agy_path(env.home, env.agy_session)
    append_agy_turn(
        agy_file,
        input_key=tail_key,
        input_text="Late tail prompt",
        reply_text="MEIVA_DISPLAY_TO_USER\nAgy delayed tail",
    )
    env.switch(agent, Harness.ANTIGRAVITY, Harness.CLAUDE_CODE)

    _ = db_conn.execute(
        "UPDATE runtime_record_bindings SET state='recovering' WHERE agent_id=%s AND epoch=0",
        (agent,),
    )
    db_conn.commit()
    hidden = agy_file.with_suffix(".hidden")
    _ = agy_file.rename(hidden)

    _, _ = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="e1-b", reply_body="Claude active turn"
    )
    e1_stream = db_conn.execute(
        "SELECT epoch, context_id, last_seq FROM agent_runtime_streams WHERE agent_id=%s",
        (agent,),
    ).fetchone()
    assert e1_stream is not None and e1_stream[0] == 1 and isinstance(e1_stream[1], UUID)
    assert isinstance(e1_stream[2], int)
    e1_ctx = e1_stream[1]
    e1_seq = e1_stream[2]
    assert e1_ctx != e0_ctx
    db_conn.commit()

    _ = hidden.rename(agy_file)
    _ = db_conn.execute(
        "UPDATE runtime_record_bindings SET state='active', next_check_at='-infinity' "
        "WHERE agent_id=%s AND epoch=0",
        (agent,),
    )
    db_conn.commit()
    await env.recovery.recover_once()
    await env.settle_publications(agent)

    after_stream = db_conn.execute(
        "SELECT epoch, context_id, last_seq FROM agent_runtime_streams WHERE agent_id=%s",
        (agent,),
    ).fetchone()
    assert after_stream is not None and isinstance(after_stream[2], int)
    assert after_stream[0] == 1
    assert after_stream[1] == e1_ctx
    assert after_stream[2] > e1_seq

    late_events = db_conn.execute(
        "SELECT epoch, context_id, kind FROM agent_runtime_events "
        "WHERE agent_id=%s AND seq > %s ORDER BY seq",
        (agent, e1_seq),
    ).fetchall()
    assert any(row[2] == "reply" for row in late_events)
    assert all(row[0] == 0 and row[1] == e0_ctx for row in late_events)
    env.assert_epoch_sealed(
        agent,
        expected_epoch=1,
        expected_replies_in_epoch=1,
        expected_pub_bodies=("Agy initial", "Claude active turn", "Agy delayed tail"),
    )


async def test_incident_405_isomorphic_online_recovery_without_backfill(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)

    _, _ = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e0-t1", reply_body="Epoch 0 baseline"
    )
    e0_tail_key = insert_claimed_chat(db_conn, agent, "Epoch 0 tail")
    agy_file = agy_path(env.home, env.agy_session)
    append_agy_turn(
        agy_file,
        input_key=e0_tail_key,
        input_text="Epoch 0 tail",
        reply_text="MEIVA_DISPLAY_TO_USER\nEpoch 0 unsealed tail",
    )
    e0_end = agy_file.stat().st_size

    pre_claude_key = insert_claimed_chat(db_conn, agent, "Pre-existing Claude turn")
    claude_file = claude_path(env.home, env.workspace, env.claude_session)
    append_claude_turn(
        claude_file,
        input_key=pre_claude_key,
        input_text="Pre-existing Claude turn",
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
            "",
            "",
            "claude_code",
            48,
        )
    )

    e2_key = insert_claimed_chat(db_conn, agent, "Middle epoch 2 prompt")
    append_agy_turn(
        agy_file,
        input_key=e2_key,
        input_text="Middle epoch 2 prompt",
        reply_text="MEIVA_DISPLAY_TO_USER\nMiddle epoch 2 reply",
    )
    e2_end = agy_file.stat().st_size

    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET ended_at=clock_timestamp(), source_end=%s "
            "WHERE agent_id=%s AND seq=0",
            (e0_end, agent),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs "
            "(agent_id,seq,harness,session_id,source_start,source_end,ended_at,switched_by) "
            "VALUES (%s,1,'claude_code',%s,%s,%s,clock_timestamp(),'user')",
            (agent, env.claude_session, claude_start, claude_start),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs "
            "(agent_id,seq,harness,session_id,source_start,source_end,ended_at,switched_by) "
            "VALUES (%s,2,'antigravity',%s,%s,%s,clock_timestamp(),'user')",
            (agent, env.agy_session, e0_end, e2_end),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs "
            "(agent_id,seq,harness,session_id,source_start,switched_by) "
            "VALUES (%s,3,'claude_code',%s,%s,'user')",
            (agent, env.claude_session, claude_start),
        )
        _ = db_conn.execute(
            "UPDATE agents_meta SET harness='claude_code', status='idling', "
            "runtime_generation=NULL, runtime_owner=NULL WHERE id=%s",
            (agent,),
        )

    warnings: list[str] = []
    sink_id = logger.add(warnings.append, level="WARNING", format="{message}")
    try:
        inc3, emitted3 = await env.run_visible_turn(
            agent, Harness.CLAUDE_CODE, turn_tag="e3-live", reply_body="Epoch 3 online reply"
        )
    finally:
        logger.remove(sink_id)
    assert any(
        f"skipping ended unbound external epoch 2 for agent {agent}" in msg for msg in warnings
    )
    assert emitted3 and inc3.write_lease is not None and inc3.write_lease.epoch == 3
    env.assert_epoch_sealed(
        agent,
        expected_epoch=3,
        expected_replies_in_epoch=1,
        expected_pub_bodies=(
            "Epoch 0 baseline",
            "Epoch 0 unsealed tail",
            "Epoch 3 online reply",
        ),
    )
    e0_binding = db_conn.execute(
        "SELECT b.state, w.complete_position, w.range_end "
        "FROM runtime_record_bindings b "
        "JOIN runtime_source_watermarks w ON w.binding_id=b.binding_id AND w.source_kind='record' "
        "WHERE b.agent_id=%s AND b.epoch=0",
        (agent,),
    ).fetchone()
    assert e0_binding == ("recovering", e0_end, e0_end)
    db_conn.commit()
