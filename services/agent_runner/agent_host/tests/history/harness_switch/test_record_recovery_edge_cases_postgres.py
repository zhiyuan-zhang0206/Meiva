from __future__ import annotations

from collections.abc import Coroutine
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime, settle_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from base.agents.runtime_events.model import TimelineConflictError
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db import Database
from base.events.live.bus import EventBus
from base.lm.harness.registry import SessionRecord
from base.lm.harness.session.transcript.record_file import UnreadRows
from base.log import logger
from base.native_process.runtime_incarnation import StaleIncarnationError
from services.agent_runner.agent_host.scheduling.record_recovery.store import (
    RecordStore,
    StaleSourceError,
)
from services.agent_runner.agent_host.scheduling.record_recovery.timeline import RecordTimeline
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


@dataclass
class _WarnCapture:
    messages: list[str]
    sink_id: int

    @classmethod
    def start(cls) -> _WarnCapture:
        msgs: list[str] = []
        sink_id = logger.add(msgs.append, level="WARNING", format="{message}")
        return cls(msgs, sink_id)

    def stop(self) -> None:
        logger.remove(self.sink_id)


async def test_isolated_reserve_only_creates_binding_without_ensure_current(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    pre_key = insert_claimed_chat(db_conn, agent, "Old prompt")
    cl_file = claude_path(env.home, env.workspace, env.claude_session)
    append_claude_turn(
        cl_file,
        input_key=pre_key,
        input_text="Old prompt",
        reply_text="MEIVA_DISPLAY_TO_USER\nPre-existing",
        turn_tag="pre",
    )
    start_pos = cl_file.stat().st_size
    env.registry.save(
        SessionRecord(
            agent, env.claude_session, str(env.workspace), "claude", "", "", "claude_code", 2
        )
    )
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET session_id=%s, source_start=%s "
            "WHERE agent_id=%s AND seq=0",
            (env.claude_session, start_pos, agent),
        )

    _ = insert(db_conn, agent)
    inc = await admit_hosted_runtime(
        aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc is not None
    await env.recovery._launches.reserve(inc, MACHINE, Harness.CLAUDE_CODE)
    binding = db_conn.execute(
        "SELECT state, session_id FROM runtime_record_bindings WHERE agent_id=%s AND epoch=0",
        (agent,),
    ).fetchone()
    assert binding == ("active", env.claude_session)
    db_conn.commit()
    assert await settle_hosted_runtime(aops_pool, inc, bus=event_bus)


async def test_isolated_ensure_current_and_idle_wake_bind_unbound_epoch(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    cl_file = claude_path(env.home, env.workspace, env.claude_session)
    pre_key = insert_claimed_chat(db_conn, agent, "Old prompt")
    append_claude_turn(
        cl_file,
        input_key=pre_key,
        input_text="Old prompt",
        reply_text="MEIVA_DISPLAY_TO_USER\nPre-existing",
        turn_tag="pre",
    )
    start_pos = cl_file.stat().st_size
    new_key = insert_claimed_chat(db_conn, agent, "New prompt")
    append_claude_turn(
        cl_file,
        input_key=new_key,
        input_text="New prompt",
        reply_text="MEIVA_DISPLAY_TO_USER\nIdle discovered reply",
        turn_tag="idle-new",
    )
    env.registry.save(
        SessionRecord(
            agent, env.claude_session, str(env.workspace), "claude", "", "", "claude_code", 3
        )
    )
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET session_id=%s, source_start=%s "
            "WHERE agent_id=%s AND seq=0",
            (env.claude_session, start_pos, agent),
        )
        _ = db_conn.execute(
            "INSERT INTO runtime_record_bindings "
            "(binding_id,agent_id,epoch,session_id,harness,machine,placement_revision,"
            "process_generation,state,interest) "
            "VALUES (%s,%s,0,NULL,'claude_code',%s,0,1,'compatibility_read_only',FALSE)",
            (uuid4(), agent, MACHINE),
        )

    woken = await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=1.0)
    assert woken == [agent]
    await env.recovery.recover_once()
    await env.settle_publications(agent)

    env.assert_epoch_sealed(
        agent,
        expected_epoch=0,
        expected_replies_in_epoch=1,
        expected_pub_bodies=("Idle discovered reply",),
    )


async def test_null_source_start_on_existing_session_starts_at_eof_and_skips_history(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    cl_file = claude_path(env.home, env.workspace, env.claude_session)
    old_key = insert_claimed_chat(db_conn, agent, "Ancient prompt")
    append_claude_turn(
        cl_file,
        input_key=old_key,
        input_text="Ancient prompt",
        reply_text="MEIVA_DISPLAY_TO_USER\nHistorical reply must not publish",
        turn_tag="hist-1",
    )
    eof_before = cl_file.stat().st_size
    env.registry.save(
        SessionRecord(
            agent, env.claude_session, str(env.workspace), "claude", "", "", "claude_code", 4
        )
    )
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET session_id=%s, source_start=NULL "
            "WHERE agent_id=%s AND seq=0",
            (env.claude_session, agent),
        )

    cap = _WarnCapture.start()
    try:
        await env.recovery.recover_once()
    finally:
        cap.stop()
    assert any("unknown source_start; starting at current EOF" in msg for msg in cap.messages)
    await env.settle_publications(agent)

    pubs_before = db_conn.execute(
        "SELECT count(*) FROM agent_publications WHERE agent_id=%s", (agent,)
    ).fetchone()
    assert pubs_before == (0,)
    wm = db_conn.execute(
        "SELECT epoch_start, complete_position FROM runtime_source_watermarks w "
        "JOIN runtime_record_bindings b USING (binding_id) "
        "WHERE b.agent_id=%s AND b.epoch=0 AND w.source_kind='record'",
        (agent,),
    ).fetchone()
    assert wm == (eof_before, eof_before)
    db_conn.commit()

    _, _ = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="after-eof", reply_body="Fresh reply after EOF"
    )
    env.assert_epoch_sealed(
        agent,
        expected_epoch=0,
        expected_replies_in_epoch=1,
        expected_pub_bodies=("Fresh reply after EOF",),
    )


async def test_close_ended_snaps_midline_source_end_to_last_complete_boundary(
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
    agy_file = agy_path(env.home, env.agy_session)
    tail_key = insert_claimed_chat(db_conn, agent, "Tail before partial")
    append_agy_turn(
        agy_file,
        input_key=tail_key,
        input_text="Tail before partial",
        reply_text="MEIVA_DISPLAY_TO_USER\nComplete tail reply",
    )
    complete_end = agy_file.stat().st_size
    with agy_file.open("ab") as handle:
        _ = handle.write(b'{"type":"PLANNER_RESPONSE","partial":tru')
    midline_end = agy_file.stat().st_size
    assert midline_end > complete_end

    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET ended_at=clock_timestamp(), source_end=%s "
            "WHERE agent_id=%s AND seq=0",
            (midline_end, agent),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) "
            "VALUES (%s,1,'claude_code','operator')",
            (agent,),
        )
        _ = db_conn.execute(
            "UPDATE agents_meta SET harness='claude_code', status='idling' WHERE id=%s",
            (agent,),
        )
        _ = db_conn.execute(
            "UPDATE runtime_record_bindings SET next_check_at='-infinity' WHERE agent_id=%s",
            (agent,),
        )

    cap = _WarnCapture.start()
    try:
        await env.recovery.recover_once()
    finally:
        cap.stop()
    assert any("landed mid-line" in msg for msg in cap.messages)
    await env.settle_publications(agent)

    wm = db_conn.execute(
        "SELECT b.state, w.complete_position, w.range_end "
        "FROM runtime_record_bindings b "
        "JOIN runtime_source_watermarks w ON w.binding_id=b.binding_id AND w.source_kind='record' "
        "WHERE b.agent_id=%s AND b.epoch=0",
        (agent,),
    ).fetchone()
    assert wm == ("recovering", complete_end, complete_end)
    env.assert_epoch_sealed(
        agent,
        expected_epoch=0,
        expected_replies_in_epoch=2,
        expected_pub_bodies=("First reply", "Complete tail reply"),
    )


@pytest.mark.parametrize(
    "defect",
    ["missing_source_end", "missing_watermark", "missing_file"],
)
async def test_close_ended_abandons_unclosable_binding_and_unblocks_return(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    defect: str,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    _, _ = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="e0-t1", reply_body="Initial claude"
    )
    cl_file = claude_path(env.home, env.workspace, env.claude_session)
    env.switch(agent, Harness.CLAUDE_CODE, Harness.ANTIGRAVITY)

    if defect == "missing_source_end":
        with db_conn.transaction():
            _ = db_conn.execute(
                "UPDATE agent_harness_epochs SET source_end=NULL WHERE agent_id=%s AND seq=0",
                (agent,),
            )
    elif defect == "missing_watermark":
        with db_conn.transaction():
            _ = db_conn.execute(
                "DELETE FROM runtime_source_watermarks WHERE binding_id IN "
                "(SELECT binding_id FROM runtime_record_bindings WHERE agent_id=%s AND epoch=0)",
                (agent,),
            )
    elif defect == "missing_file":
        cl_file.unlink()

    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE runtime_record_bindings SET next_check_at='-infinity' WHERE agent_id=%s",
            (agent,),
        )

    cap = _WarnCapture.start()
    try:
        await env.recovery.recover_once()
    finally:
        cap.stop()
    assert any("closing unlocatable ended record binding" in msg for msg in cap.messages)

    old_binding = db_conn.execute(
        "SELECT state, interest FROM runtime_record_bindings WHERE agent_id=%s AND epoch=0",
        (agent,),
    ).fetchone()
    assert old_binding == ("compatibility_read_only", False)
    db_conn.commit()

    _, _ = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e1-agy", reply_body="Agy middle"
    )
    env.switch(agent, Harness.ANTIGRAVITY, Harness.CLAUDE_CODE)
    inc2, _ = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="e2-ret", reply_body="Claude recovered after defect"
    )
    assert inc2.write_lease is not None and inc2.write_lease.epoch == 2
    if defect == "missing_source_end":
        env.assert_epoch_sealed(
            agent,
            expected_epoch=2,
            expected_replies_in_epoch=1,
            expected_pub_bodies=("Initial claude", "Agy middle", "Claude recovered after defect"),
        )
    else:
        assert db_conn.execute(
            "SELECT epoch FROM agent_runtime_streams WHERE agent_id=%s", (agent,)
        ).fetchone() == (2,)
        assert db_conn.execute(
            "SELECT count(*) FROM agent_runtime_events "
            "WHERE agent_id=%s AND epoch=2 AND kind='reply' AND provenance='provider'",
            (agent,),
        ).fetchone() == (1,)
        assert db_conn.execute(
            "SELECT count(*) FROM agent_publications WHERE agent_id=%s", (agent,)
        ).fetchone() == (3,)
        e2_pub = db_conn.execute(
            "SELECT w.locator, e.start_pos, e.end_pos FROM agent_publications p "
            "JOIN agent_runtime_events e ON e.agent_id=p.agent_id AND e.source_key=p.runtime_source_key "
            "JOIN runtime_source_watermarks w ON w.binding_id=e.binding_id AND w.source_kind='record' "
            "WHERE p.agent_id=%s AND e.epoch=2",
            (agent,),
        ).fetchone()
        assert e2_pub is not None
        with Path(str(e2_pub[0])).open("rb") as handle:
            _ = handle.seek(int(e2_pub[1]))
            raw = handle.read(int(e2_pub[2]) - int(e2_pub[1])).decode("utf-8")
        assert "Claude recovered after defect" in raw
        db_conn.commit()


async def test_returning_harness_missing_file_warns_and_backs_off_in_wake_ids(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    timers = _ManualTimers()
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path, timers=timers)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    env.registry.save(
        SessionRecord(
            agent, env.claude_session, str(env.workspace), "claude", "", "", "claude_code", 7
        )
    )
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET session_id=%s, source_start=128 "
            "WHERE agent_id=%s AND seq=0",
            (env.claude_session, agent),
        )

    cap = _WarnCapture.start()
    try:
        assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=1.0) == []
        _ = insert(db_conn, agent)
        inc = await admit_hosted_runtime(
            aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
        )
        assert inc is not None
        assert await env.recovery.before_turn(inc, Harness.CLAUDE_CODE)
        assert await settle_hosted_runtime(aops_pool, inc, bus=event_bus)
    finally:
        cap.stop()
    assert any("record file missing on disk" in msg for msg in cap.messages)

    cl_file = claude_path(env.home, env.workspace, env.claude_session)
    _ = insert_claimed_chat(db_conn, agent, "Restored")
    append_claude_turn(
        cl_file,
        input_key="restored-key",
        input_text="Restored",
        reply_text="MEIVA_DISPLAY_TO_USER\nRestored reply",
        turn_tag="restored",
    )
    assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=1.0) == []
    timers.advance(20.0)
    assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=1.0) == [agent]


async def test_host_recovery_isolates_step_failures_and_never_blocks_turns_or_crashes(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)
    _, _ = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e0-base", reply_body="Base reply"
    )

    extra_key = insert_claimed_chat(db_conn, agent, "Isolated seal check")
    append_agy_turn(
        agy_path(env.home, env.agy_session),
        input_key=extra_key,
        input_text="Isolated seal check",
        reply_text="MEIVA_DISPLAY_TO_USER\nSealed despite close_ended failure",
    )
    _ = insert(db_conn, agent)
    inc = await admit_hosted_runtime(
        aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc is not None

    original_close = env.recovery._launches.close_ended
    original_reserve = env.recovery._launches.reserve
    env.recovery._launches.close_ended = AsyncMock(
        side_effect=StaleSourceError("injected close failure")
    )
    env.recovery._launches.reserve = AsyncMock(
        side_effect=TimelineConflictError("injected reserve conflict")
    )
    cap = _WarnCapture.start()
    try:
        assert await env.recovery.before_turn(inc, Harness.ANTIGRAVITY) is True
    finally:
        cap.stop()
        env.recovery._launches.close_ended = original_close
        env.recovery._launches.reserve = original_reserve

    assert any("record recovery close_ended deferred" in msg for msg in cap.messages)
    assert any("record launch reserve failed" in msg for msg in cap.messages)
    assert await settle_hosted_runtime(aops_pool, inc, bus=event_bus)
    await env.settle_publications(agent)
    env.assert_epoch_sealed(
        agent,
        expected_epoch=0,
        expected_replies_in_epoch=2,
        expected_pub_bodies=("Base reply", "Sealed despite close_ended failure"),
    )

    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET ended_at=clock_timestamp() "
            "WHERE agent_id=%s AND seq=0",
            (agent,),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) "
            "VALUES (%s,1,'kimi_code','operator')",
            (agent,),
        )
        _ = db_conn.execute(
            "UPDATE agents_meta SET harness='kimi_code', status='idling' WHERE id=%s",
            (agent,),
        )

    cap_kimi = _WarnCapture.start()
    try:
        await env.recovery._launches.ensure_current(inc, MACHINE)
        await env.recovery.recover_once()
    finally:
        cap_kimi.stop()
    assert any("unsupported harness 'kimi_code'" in msg for msg in cap_kimi.messages)


async def test_record_timeline_refuses_mismatched_lease_without_advancing_watermark(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)
    _, _ = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e0-ok", reply_body="Initial ok"
    )
    before_pos = db_conn.execute(
        "SELECT w.complete_position FROM runtime_source_watermarks w "
        "JOIN runtime_record_bindings b USING (binding_id) "
        "WHERE b.agent_id=%s AND b.epoch=0 AND w.source_kind='record'",
        (agent,),
    ).fetchone()
    assert before_pos is not None

    next_key = insert_claimed_chat(db_conn, agent, "Unsealed with stale lease")
    append_agy_turn(
        agy_path(env.home, env.agy_session),
        input_key=next_key,
        input_text="Unsealed with stale lease",
        reply_text="MEIVA_DISPLAY_TO_USER\nMust not be swallowed",
    )

    _ = insert(db_conn, agent)
    inc = await admit_hosted_runtime(
        aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc is not None and inc.write_lease is not None
    wrong_epoch_inc = replace(inc, write_lease=replace(inc.write_lease, epoch=99))
    prepared_list = await env.recovery._recovery.scanner.prepare(wrong_epoch_inc, MACHINE)
    record_prepared = [item for item in prepared_list if item.watermark.source_kind == "record"]
    assert len(record_prepared) == 1

    store = RecordStore(
        aops_pool,
        writer_guard=AsyncMock(return_value=None),
        produce_timeline=RecordTimeline(UserDeliveryMode.PREFIX, UnreadRows()),
    )
    with pytest.raises(StaleIncarnationError):
        _ = await store.seal(
            wrong_epoch_inc,
            record_prepared[0],
            uuid4(),
            reduce=AsyncMock(return_value=()),
        )

    after_pos = db_conn.execute(
        "SELECT w.complete_position FROM runtime_source_watermarks w "
        "JOIN runtime_record_bindings b USING (binding_id) "
        "WHERE b.agent_id=%s AND b.epoch=0 AND w.source_kind='record'",
        (agent,),
    ).fetchone()
    assert after_pos == before_pos
    db_conn.commit()
    assert await settle_hosted_runtime(aops_pool, inc, bus=event_bus)
