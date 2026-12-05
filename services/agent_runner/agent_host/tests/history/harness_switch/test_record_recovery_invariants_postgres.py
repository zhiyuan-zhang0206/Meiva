from __future__ import annotations

from collections.abc import Coroutine
from dataclasses import dataclass
from json import dumps
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime, settle_hosted_runtime
from agent.ownership.inbound import RuntimeOwnershipLostError
from agent.ownership.tests.ownership_support import insert
from base.agents.history.transcript_timeline.record.fork_floor import (
    fork_floor_path,
    write_fork_floor,
)
from base.agents.messages.inbound import EXTERNAL_TIMELINE_PENDING
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock.tests.fakes import system_clock
from base.db import Database
from base.events.live.bus import EventBus
from base.lm.harness import TurnOrigin, TurnStarted
from base.lm.harness.registry import SessionRecord
from base.log import logger
from base.log.tests.log_records import LogRecords
from base.native_process.runtime_incarnation import StaleIncarnationError
from services.agent_runner.agent_host.scheduling.record_recovery.files import ZERO_CUT
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    BindingSpec,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.store import StaleSourceError
from services.agent_runner.agent_host.tests.history.harness_switch.switch_recovery_support import (
    MACHINE,
    SwitchEnv,
    append_claude_turn,
    claude_path,
    create_stream_agent,
    insert_claimed_chat,
)
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts


@dataclass
class _ManualTimers:
    now: float = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def asleep(self, seconds: float) -> Coroutine[object, object, None]:
        async def _advance() -> None:
            self.now += seconds

        return _advance()

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def test_q3_preexisting_session_before_epoch_start_starts_at_eof(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    loguru_records: LogRecords,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    cl_file = claude_path(env.home, env.workspace, env.claude_session)
    old_key = insert_claimed_chat(db_conn, agent, "Old history")
    append_claude_turn(
        cl_file,
        input_key=old_key,
        input_text="Old history",
        reply_text="MEIVA_DISPLAY_TO_USER\nHistorical reply must not replay",
        turn_tag="hist",
    )
    hist_eof = cl_file.stat().st_size
    env.registry.save(
        SessionRecord(
            agent,
            env.claude_session,
            str(env.workspace),
            "claude",
            "2026-12-01T00:00:00+00:00",
            "2026-12-01T00:00:00+00:00",
            "claude_code",
            1,
        )
    )
    await env.recovery.recover_once()
    epoch_start = db_conn.execute(
        "SELECT w.epoch_start FROM runtime_source_watermarks w "
        "JOIN runtime_record_bindings b USING (binding_id) "
        "WHERE b.agent_id=%s AND b.epoch=0 AND w.source_kind='record'",
        (agent,),
    ).fetchone()
    assert epoch_start == (hist_eof,)
    db_conn.commit()
    await env.settle_publications(agent)
    assert db_conn.execute(
        "SELECT count(*) FROM agent_runtime_events WHERE agent_id=%s AND kind='reply'",
        (agent,),
    ).fetchone() == (0,)
    db_conn.commit()

    new_key = insert_claimed_chat(db_conn, agent, "Current turn")
    append_claude_turn(
        cl_file,
        input_key=new_key,
        input_text="Current turn",
        reply_text="MEIVA_DISPLAY_TO_USER\nCurrent reply only",
        turn_tag="cur",
    )
    await env.recovery.recover_once()
    await env.settle_publications(agent)
    env.assert_epoch_sealed(
        agent,
        expected_epoch=0,
        expected_replies_in_epoch=1,
        expected_pubs=((0, "Current reply only"),),
    )

    event_name = "runtime_timeline_untimed_record_rows"
    counts = loguru_records.extras(event=event_name, level="INFO")
    assert [event["count"] for event in counts] == [1]
    assert loguru_records.extras(event=event_name, level="WARNING") == []


async def test_p2_seal_open_prior_preserves_current_epoch_pending(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    _, _ = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="p2-e0", reply_body="Epoch 0 reply"
    )
    env.switch(agent, Harness.CLAUDE_CODE, Harness.ANTIGRAVITY)
    with db_conn.transaction():
        old_pending = db_conn.execute(
            "INSERT INTO inbound_messages (agent_id,content,kind,payload,status) "
            "VALUES (%s,'old','chat',%s::jsonb,'done') RETURNING id",
            (agent, dumps({EXTERNAL_TIMELINE_PENDING: True, "external_attempt_epoch": 0})),
        ).fetchone()
        cur_pending = db_conn.execute(
            "INSERT INTO inbound_messages (agent_id,content,kind,payload,status) "
            "VALUES (%s,'cur','chat',%s::jsonb,'done') RETURNING id",
            (agent, dumps({EXTERNAL_TIMELINE_PENDING: True, "external_attempt_epoch": 1})),
        ).fetchone()
    assert old_pending is not None and cur_pending is not None

    await env.close_legacy_prior(agent, 1)
    _, _ = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="p2-e1", reply_body="Epoch 1 reply"
    )
    rows = db_conn.execute(
        "SELECT id, (payload ? %s) FROM inbound_messages WHERE id = ANY(%s) ORDER BY id",
        (EXTERNAL_TIMELINE_PENDING, [old_pending[0], cur_pending[0]]),
    ).fetchall()
    assert rows == [(old_pending[0], False), (cur_pending[0], True)]
    db_conn.commit()


async def test_s6_seal_open_prior_truncates_at_greatest_of_complete_and_handoff_end(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    _, _ = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="s6-e0", reply_body="Epoch 0 reply"
    )
    handoff_digest = "ab" * 32
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE runtime_source_watermarks w "
            "SET complete_position=100, handoff_end=250, handoff_anchor_digest=%s "
            "FROM runtime_record_bindings b "
            "WHERE w.binding_id=b.binding_id AND b.agent_id=%s AND b.epoch=0",
            (handoff_digest, agent),
        )
    env.switch(agent, Harness.CLAUDE_CODE, Harness.ANTIGRAVITY)
    await env.close_legacy_prior(agent, 1)
    _, _ = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="s6-e1", reply_body="Epoch 1 reply"
    )
    sealed_ends = db_conn.execute(
        "SELECT w.source_kind, w.range_end, w.end_anchor_digest "
        "FROM runtime_source_watermarks w "
        "JOIN runtime_record_bindings b USING (binding_id) "
        "WHERE b.agent_id=%s AND b.epoch=0 ORDER BY w.source_kind",
        (agent,),
    ).fetchall()
    assert sealed_ends
    assert all(row[1:] == (250, handoff_digest) for row in sealed_ends)
    db_conn.commit()


async def test_s8_register_failure_preserves_prior_binding_and_pending(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    _, _ = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="s8-e0", reply_body="Epoch 0 reply"
    )
    cl_file = claude_path(env.home, env.workspace, env.claude_session)
    with db_conn.transaction():
        pending_row = db_conn.execute(
            "INSERT INTO inbound_messages (agent_id,content,kind,payload,status) "
            "VALUES (%s,'pend','chat',%s::jsonb,'done') RETURNING id",
            (agent, dumps({EXTERNAL_TIMELINE_PENDING: True, "external_attempt_epoch": 0})),
        ).fetchone()
    assert pending_row is not None
    env.switch(agent, Harness.CLAUDE_CODE, Harness.ANTIGRAVITY)
    env.switch(agent, Harness.ANTIGRAVITY, Harness.CLAUDE_CODE)
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET source_start=NULL WHERE agent_id=%s AND seq=2",
            (agent,),
        )

    _ = insert(db_conn, agent)
    inc = await admit_hosted_runtime(
        aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc is not None
    spec = BindingSpec(uuid4(), agent, 2, env.claude_session, "claude_code", MACHINE, 0, 1, None)
    overlapping = SourceRegistration(
        RECORD,
        f"claude_code:{env.claude_session}",
        cl_file,
        "rev-overlap",
        ZERO_CUT,
        ZERO_CUT,
        ZERO_CUT,
    )
    with pytest.raises(StaleSourceError):
        _ = await env.recovery._launches._store.register(
            inc,
            spec,
            sources=(overlapping,),
            writer_closed=True,
        )
    assert db_conn.execute(
        "SELECT state, interest FROM runtime_record_bindings WHERE agent_id=%s AND epoch=0",
        (agent,),
    ).fetchone() == ("active", True)
    assert db_conn.execute(
        "SELECT w.range_end FROM runtime_source_watermarks w "
        "JOIN runtime_record_bindings b USING (binding_id) "
        "WHERE b.agent_id=%s AND b.epoch=0 AND w.source_kind='record'",
        (agent,),
    ).fetchone() == (None,)
    assert db_conn.execute(
        "SELECT (payload ? %s) FROM inbound_messages WHERE id=%s",
        (EXTERNAL_TIMELINE_PENDING, pending_row[0]),
    ).fetchone() == (True,)
    db_conn.commit()
    assert await settle_hosted_runtime(aops_pool, inc, bus=event_bus)


async def test_o2_external_drafts_open_does_not_rewind_ahead_stream_epoch(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)
    input_key = insert_claimed_chat(db_conn, agent, "Ahead")
    _ = insert(db_conn, agent)
    inc = await admit_hosted_runtime(
        aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc is not None and inc.write_lease is not None and inc.write_lease.epoch == 0
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs "
            "(agent_id,seq,harness,switched_by,started_at,ended_at) "
            "VALUES (%s,1,'antigravity','user',now(),now())",
            (agent,),
        )
        _ = db_conn.execute(
            "UPDATE agent_runtime_streams SET epoch=1 WHERE agent_id=%s",
            (agent,),
        )
    drafts = ExternalDrafts(
        aops_pool,
        inc,
        UserDeliveryMode.PREFIX,
        lambda _payload: None,
        None,
        bus=event_bus,
        clock=system_clock(),
    )
    warns: list[str] = []
    sink = logger.add(warns.append, level="WARNING", format="{level.name}:{message}")
    try:
        await drafts.observe(
            TurnStarted("ahead-1", TurnOrigin.INPUT, (input_key,), 1), env.agy_session
        )
    finally:
        logger.remove(sink)
    assert any(
        msg.startswith("WARNING:") and "active stream epoch 1 differs from lease" in msg
        for msg in warns
    )
    assert db_conn.execute(
        "SELECT epoch FROM agent_runtime_streams WHERE agent_id=%s", (agent,)
    ).fetchone() == (1,)
    db_conn.commit()
    assert await settle_hosted_runtime(aops_pool, inc, bus=event_bus)


async def test_l2_switch_to_native_retires_pending_launch_without_a_wake(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    _ = insert(db_conn, agent)
    inc = await admit_hosted_runtime(
        aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc is not None
    await env.recovery._launches.reserve(inc, MACHINE, Harness.CLAUDE_CODE)
    assert await settle_hosted_runtime(aops_pool, inc, bus=event_bus)
    await env.apply_switch(agent, Harness.MEIVA)

    assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=0.0) == []
    assert db_conn.execute(
        "SELECT state, interest FROM runtime_record_bindings WHERE agent_id=%s AND epoch=0",
        (agent,),
    ).fetchone() == ("compatibility_read_only", False)
    assert db_conn.execute(
        "SELECT count(*) FROM runtime_record_bindings WHERE agent_id=%s AND epoch=1",
        (agent,),
    ).fetchone() == (0,)
    db_conn.commit()


async def test_l1_switch_retires_ended_launch_pending_before_reserve(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    _ = insert(db_conn, agent)
    inc0 = await admit_hosted_runtime(
        aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc0 is not None
    await env.recovery._launches.reserve(inc0, MACHINE, Harness.CLAUDE_CODE)
    assert await settle_hosted_runtime(aops_pool, inc0, bus=event_bus)
    await env.apply_switch(agent, Harness.ANTIGRAVITY)

    _ = insert(db_conn, agent)
    inc1 = await admit_hosted_runtime(
        aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc1 is not None
    await env.recovery._launches.reserve(inc1, MACHINE, Harness.ANTIGRAVITY)
    assert db_conn.execute(
        "SELECT epoch, state, interest FROM runtime_record_bindings "
        "WHERE agent_id=%s ORDER BY epoch",
        (agent,),
    ).fetchall() == [
        (0, "compatibility_read_only", False),
        (1, "launch_pending", False),
    ]
    db_conn.commit()
    assert await settle_hosted_runtime(aops_pool, inc1, bus=event_bus)


async def test_b1_fork_floor_overrides_smaller_source_start(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    parent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    child = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    cl_file = claude_path(env.home, env.workspace, env.claude_session)
    parent_key = insert_claimed_chat(db_conn, parent, "Parent turn")
    append_claude_turn(
        cl_file,
        input_key=parent_key,
        input_text="Parent turn",
        reply_text="MEIVA_DISPLAY_TO_USER\nParent reply must be skipped",
        turn_tag="parent",
    )
    floor_pos = cl_file.stat().st_size
    child_key = insert_claimed_chat(db_conn, child, "Child turn")
    append_claude_turn(
        cl_file,
        input_key=child_key,
        input_text="Child turn",
        reply_text="MEIVA_DISPLAY_TO_USER\nChild reply only",
        turn_tag="child",
    )
    write_fork_floor(
        fork_floor_path(env.meiva_home, child, Harness.CLAUDE_CODE),
        session_id=env.claude_session,
        floor=floor_pos,
    )
    env.registry.save(
        SessionRecord(
            child,
            env.claude_session,
            str(env.workspace),
            "claude",
            "2026-12-01T00:00:00+00:00",
            "2026-12-01T00:00:00+00:00",
            "claude_code",
            1,
        )
    )
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agents_meta "
            "SET fork_source_agent_id=%s, fork_source_checkpoint_id='ckpt-1' "
            "WHERE id=%s",
            (parent, child),
        )
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET session_id=%s, source_start=10 "
            "WHERE agent_id=%s AND seq=0",
            (env.claude_session, child),
        )
    await env.recovery.recover_once()
    assert db_conn.execute(
        "SELECT w.epoch_start FROM runtime_source_watermarks w "
        "JOIN runtime_record_bindings b USING (binding_id) "
        "WHERE b.agent_id=%s AND b.epoch=0 AND w.source_kind='record'",
        (child,),
    ).fetchone() == (floor_pos,)
    db_conn.commit()
    await env.settle_publications(child)
    env.assert_epoch_sealed(
        child,
        expected_epoch=0,
        expected_replies_in_epoch=1,
        expected_pubs=((0, "Child reply only"),),
    )


async def test_attach_register_failure_records_backoff_and_skips_until_elapsed(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    timers = _ManualTimers()
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path, timers=timers)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    _ = insert(db_conn, agent)
    inc = await admit_hosted_runtime(
        aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc is not None
    await env.recovery._launches.reserve(inc, MACHINE, Harness.CLAUDE_CODE)
    cl_file = claude_path(env.home, env.workspace, env.claude_session)
    k = insert_claimed_chat(db_conn, agent, "Attach turn")
    append_claude_turn(
        cl_file,
        input_key=k,
        input_text="Attach turn",
        reply_text="MEIVA_DISPLAY_TO_USER\nAttach reply",
        turn_tag="att",
    )
    env.registry.save(
        SessionRecord(
            agent,
            env.claude_session,
            str(env.workspace),
            "claude",
            "2026-12-04T07:00:00+00:00",
            "2026-12-04T07:00:00+00:00",
            "claude_code",
            1,
        )
    )
    orig_register = env.recovery._launches._store.register
    failing_register = AsyncMock(side_effect=StaleSourceError("injected attach register failure"))
    env.recovery._launches._store.register = failing_register
    try:
        with pytest.raises(StaleSourceError):
            await env.recovery._launches.attach(inc, MACHINE)
        assert failing_register.await_count == 1
        assert env.recovery._launches._backoff.is_backed_off(agent, 0) is True
        assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=0.0) == []
        await env.recovery._launches.attach(inc, MACHINE)
        assert failing_register.await_count == 1
        timers.advance(5.0)
        with pytest.raises(StaleSourceError):
            await env.recovery._launches.attach(inc, MACHINE)
        assert failing_register.await_count == 2
    finally:
        env.recovery._launches._store.register = orig_register

    timers.advance(10.0)
    await env.recovery._launches.attach(inc, MACHINE)
    assert env.recovery._launches._backoff.is_backed_off(agent, 0) is False
    env.recovery._launches._backoff.record(agent, 0)
    timers.advance(5.0)
    assert env.recovery._launches._backoff.is_backed_off(agent, 0) is False
    assert db_conn.execute(
        "SELECT state, session_id FROM runtime_record_bindings WHERE agent_id=%s AND epoch=0",
        (agent,),
    ).fetchone() == ("active", env.claude_session)
    db_conn.commit()
    assert await settle_hosted_runtime(aops_pool, inc, bus=event_bus)


@pytest.mark.parametrize("exc_cls", [RuntimeOwnershipLostError, StaleIncarnationError])
async def test_attach_ownership_loss_does_not_record_backoff(
    exc_cls: type[Exception],
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    timers = _ManualTimers()
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path, timers=timers)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    _ = insert(db_conn, agent)
    inc = await admit_hosted_runtime(
        aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc is not None
    await env.recovery._launches.reserve(inc, MACHINE, Harness.CLAUDE_CODE)
    cl_file = claude_path(env.home, env.workspace, env.claude_session)
    k = insert_claimed_chat(db_conn, agent, "Ownership race")
    append_claude_turn(
        cl_file,
        input_key=k,
        input_text="Ownership race",
        reply_text="MEIVA_DISPLAY_TO_USER\nOwnership race reply",
        turn_tag="own",
    )
    env.registry.save(
        SessionRecord(
            agent,
            env.claude_session,
            str(env.workspace),
            "claude",
            "2026-12-04T07:00:00+00:00",
            "2026-12-04T07:00:00+00:00",
            "claude_code",
            1,
        )
    )
    orig_register = env.recovery._launches._store.register
    env.recovery._launches._store.register = AsyncMock(side_effect=exc_cls("lost ownership"))
    try:
        with pytest.raises(exc_cls):
            await env.recovery._launches.attach(inc, MACHINE)
        assert env.recovery._launches._backoff.is_backed_off(agent, 0) is False
        assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=0.0) == [agent]
    finally:
        env.recovery._launches._store.register = orig_register

    await env.recovery._launches.attach(inc, MACHINE)
    assert db_conn.execute(
        "SELECT state, session_id FROM runtime_record_bindings WHERE agent_id=%s AND epoch=0",
        (agent,),
    ).fetchone() == ("active", env.claude_session)
    db_conn.commit()
    assert await settle_hosted_runtime(aops_pool, inc, bus=event_bus)


async def test_prior_seal_info_logs_do_not_repeat_on_attach_or_next_epoch(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    _, _ = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="inf-e0", reply_body="Epoch 0"
    )
    env.switch(agent, Harness.CLAUDE_CODE, Harness.ANTIGRAVITY)
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET session_id=%s, source_end=120, ended_at=now() "
            "WHERE agent_id=%s AND seq=1",
            (env.agy_session, agent),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs (agent_id,seq,harness,switched_by,started_at) "
            "VALUES (%s,2,'antigravity','user',now())",
            (agent,),
        )
        _ = db_conn.execute(
            "INSERT INTO inbound_messages (agent_id,content,kind,payload,status) "
            "VALUES (%s,'old','chat',%s::jsonb,'done')",
            (agent, dumps({EXTERNAL_TIMELINE_PENDING: True, "external_attempt_epoch": 0})),
        )
    infos_e2: list[str] = []
    sink = logger.add(infos_e2.append, level="INFO", format="{level.name}:{message}")
    try:
        await env.close_legacy_prior(agent, 2)
        _, _ = await env.run_visible_turn(
            agent, Harness.ANTIGRAVITY, turn_tag="inf-e2", reply_body="Epoch 2"
        )
    finally:
        logger.remove(sink)
    assert sum("cleared external_timeline_pending" in m for m in infos_e2) == 1
    assert sum("skipped ended unbound epochs" in m and "epoch=1" in m for m in infos_e2) == 1

    env.switch(agent, Harness.ANTIGRAVITY, Harness.CLAUDE_CODE)
    infos_e3: list[str] = []
    sink2 = logger.add(infos_e3.append, level="INFO", format="{level.name}:{message}")
    try:
        _, _ = await env.run_visible_turn(
            agent, Harness.CLAUDE_CODE, turn_tag="inf-e3", reply_body="Epoch 3"
        )
    finally:
        logger.remove(sink2)
    assert not any("cleared external_timeline_pending" in m for m in infos_e3)
    assert not any("skipped ended unbound epochs" in m for m in infos_e3)
