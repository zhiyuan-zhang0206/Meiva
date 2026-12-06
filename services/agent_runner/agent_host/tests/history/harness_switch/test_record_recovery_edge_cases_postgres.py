from __future__ import annotations

from collections.abc import Coroutine
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import psycopg
import pytest
from psycopg import Error as DatabaseError
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from agent.ownership.hosted import admit_hosted_runtime, settle_hosted_runtime
from agent.ownership.inbound import RuntimeOwnershipLostError
from agent.ownership.tests.ownership_support import insert
from base.agents.runtime_events.model import TimelineConflictError
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock.tests.fakes import system_clock
from base.db import Database
from base.events.live.bus import EventBus
from base.lm.harness import TurnOrigin, TurnStarted
from base.lm.harness.registry import SessionRecord
from base.log import logger
from base.native_process.runtime_incarnation import StaleIncarnationError
from services.agent_runner.agent_host.scheduling.record_recovery.files import ZERO_CUT
from services.agent_runner.agent_host.scheduling.record_recovery.host_recovery import (
    ResidentSession,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    BindingSpec,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.store import (
    RecordStore,
    StaleSourceError,
)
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


async def test_attached_resident_still_recovers_new_record_rows(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    harness = Harness.ANTIGRAVITY
    agent = create_stream_agent(db_conn, harness=harness)
    previous, _ = await env.run_visible_turn(agent, harness, turn_tag="first", reply_body="First")
    record = env.registry.load(agent, harness=harness.value)
    assert record is not None
    _ = insert(db_conn, agent)
    incarnation = await admit_hosted_runtime(
        aops_pool,
        agent,
        MACHINE,
        previous.owner,
        db=database,
        home=env.meiva_home,
        resident=previous,
    )
    assert incarnation is not None

    launches = env.recovery._launches
    assert await launches.attached_to(
        incarnation, MACHINE, harness, record.session_id, record.generation
    )
    assert not await launches.attached_to(
        incarnation, MACHINE, harness, record.session_id, record.generation + 1
    )
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE runtime_record_bindings SET state='launch_pending' WHERE agent_id=%s",
            (agent,),
        )
    assert not await launches.attached_to(
        incarnation, MACHINE, harness, record.session_id, record.generation
    )
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE runtime_record_bindings SET state='active' WHERE agent_id=%s",
            (agent,),
        )
    key = insert_claimed_chat(db_conn, agent, "A new recorded input")
    append_agy_turn(
        agy_path(env.home, record.session_id),
        input_key=key,
        input_text="A new recorded input",
        reply_text="MEIVA_DISPLAY_TO_USER\nSecond",
    )

    resident = ResidentSession(record.session_id, record.generation)
    assert await env.recovery.before_turn(incarnation, harness, resident=resident)
    assert await settle_hosted_runtime(aops_pool, incarnation, bus=event_bus)
    await env.settle_publications(agent)
    assert env.read_publications_via_prod_reader(agent) == [(0, "First"), (0, "Second")]


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: RuntimeOwnershipLostError("ownership lost"),
        lambda: StaleIncarnationError("stale lease"),
    ],
    ids=["ownership-lost", "stale-incarnation"],
)
async def test_t5_ownership_loss_stops_before_turn_and_halts_recover(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    exc_factory: object,
) -> None:
    assert callable(exc_factory)
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)
    _ = insert(db_conn, agent)
    inc = await admit_hosted_runtime(
        aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc is not None

    orig_attach = env.recovery._launches.attach
    orig_ensure = env.recovery._launches.ensure_current
    orig_prepare = env.recovery._recovery.scanner.prepare
    orig_reserve = env.recovery._launches.reserve

    ensure_mock = AsyncMock()
    seal_mock = AsyncMock()
    env.recovery._launches.attach = AsyncMock(side_effect=exc_factory())
    env.recovery._launches.ensure_current = ensure_mock
    env.recovery._recovery.scanner.prepare = seal_mock
    cap = _WarnCapture.start()
    try:
        await env.recovery.recover(inc)
    finally:
        cap.stop()
        env.recovery._launches.attach = orig_attach
        env.recovery._launches.ensure_current = orig_ensure
        env.recovery._recovery.scanner.prepare = orig_prepare

    assert ensure_mock.await_count == 0
    assert seal_mock.await_count == 0
    assert any(f"agent {agent}" in msg and "stopped" in msg for msg in cap.messages)

    env.recovery._launches.reserve = AsyncMock(side_effect=exc_factory())
    cap_bt = _WarnCapture.start()
    try:
        allowed = await env.recovery.before_turn(inc, Harness.ANTIGRAVITY)
    finally:
        cap_bt.stop()
        env.recovery._launches.reserve = orig_reserve

    assert allowed is False
    assert any(f"agent {agent}" in msg and "intent deferred" in msg for msg in cap_bt.messages)
    assert await settle_hosted_runtime(aops_pool, inc, bus=event_bus)


@pytest.mark.parametrize(
    "step_name",
    ["attach", "ensure_current", "reserve"],
)
@pytest.mark.parametrize(
    "exc_cls",
    [DatabaseError, PoolTimeout, StaleSourceError, TimelineConflictError, ValueError],
    ids=["DatabaseError", "PoolTimeout", "StaleSourceError", "TimelineConflictError", "ValueError"],
)
async def test_t5_step_failures_isolated_and_never_block_turns_or_seal(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    step_name: str,
    exc_cls: type[Exception],
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)
    _, _ = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e0-base", reply_body="Base reply"
    )
    extra_key = insert_claimed_chat(db_conn, agent, "After injected failure")
    append_agy_turn(
        agy_path(env.home, env.agy_session),
        input_key=extra_key,
        input_text="After injected failure",
        reply_text="MEIVA_DISPLAY_TO_USER\nSealed despite step failure",
    )
    _ = insert(db_conn, agent)
    inc = await admit_hosted_runtime(
        aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc is not None

    injected = AsyncMock(side_effect=exc_cls("injected"))
    orig_attach = env.recovery._launches.attach
    orig_ensure = env.recovery._launches.ensure_current
    orig_reserve = env.recovery._launches.reserve
    if step_name == "attach":
        env.recovery._launches.attach = injected
    elif step_name == "ensure_current":
        env.recovery._launches.ensure_current = injected
    else:
        env.recovery._launches.reserve = injected
    cap = _WarnCapture.start()
    try:
        allowed = await env.recovery.before_turn(inc, Harness.ANTIGRAVITY)
    finally:
        cap.stop()
        env.recovery._launches.attach = orig_attach
        env.recovery._launches.ensure_current = orig_ensure
        env.recovery._launches.reserve = orig_reserve

    assert allowed is True
    assert any(f"agent {agent}" in msg and exc_cls.__name__ in msg for msg in cap.messages)
    assert await settle_hosted_runtime(aops_pool, inc, bus=event_bus)
    await env.settle_publications(agent)
    env.assert_epoch_sealed(
        agent,
        expected_epoch=0,
        expected_replies_in_epoch=2,
        expected_pubs=((0, "Base reply"), (0, "Sealed despite step failure")),
    )


async def test_t5_unsupported_harness_warns_without_crashing_host(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)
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
    cap = _WarnCapture.start()
    try:
        await env.recovery.recover_once()
        _ = insert(db_conn, agent)
        inc = await admit_hosted_runtime(
            aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
        )
        if inc is not None:
            await env.recovery._launches.ensure_current(inc, MACHINE)
            assert await settle_hosted_runtime(aops_pool, inc, bus=event_bus)
    finally:
        cap.stop()
    assert any(
        f"agent {agent}" in msg and "unsupported harness 'kimi_code'" in msg for msg in cap.messages
    )


async def test_registration_below_epoch_source_start_is_refused(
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
        reply_text="MEIVA_DISPLAY_TO_USER\nPre-epoch reply",
        turn_tag="pre",
    )
    source_start = cl_file.stat().st_size
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET session_id=%s, source_start=%s "
            "WHERE agent_id=%s AND seq=0",
            (env.claude_session, source_start, agent),
        )
    _ = insert(db_conn, agent)
    inc = await admit_hosted_runtime(
        aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc is not None
    spec = BindingSpec(uuid4(), agent, 0, env.claude_session, "claude_code", MACHINE, 0, 1)
    source = SourceRegistration(
        RECORD,
        f"claude_code:{env.claude_session}",
        cl_file,
        env.claude_session,
        ZERO_CUT,
        ZERO_CUT,
        ZERO_CUT,
    )
    store = RecordStore(aops_pool)
    with pytest.raises(StaleSourceError, match="epoch extent"):
        _ = await store.register(inc, spec, sources=(source,), writer_closed=True)
    assert db_conn.execute(
        "SELECT count(*) FROM runtime_record_bindings WHERE agent_id=%s", (agent,)
    ).fetchone() == (0,)
    db_conn.commit()
    assert await settle_hosted_runtime(aops_pool, inc, bus=event_bus)


async def test_unbound_backoff_doubles_and_resets_on_success(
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
            agent, env.claude_session, str(env.workspace), "claude", "", "", "claude_code", 1
        )
    )
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET session_id=%s, source_start=128 "
            "WHERE agent_id=%s AND seq=0",
            (env.claude_session, agent),
        )

    assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=1.0) == []
    timers.advance(4.0)
    assert env.recovery._launches._backoff.is_backed_off(agent, 0) is True
    timers.advance(1.5)
    assert env.recovery._launches._backoff.is_backed_off(agent, 0) is False

    assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=1.0) == []
    timers.advance(9.0)
    assert env.recovery._launches._backoff.is_backed_off(agent, 0) is True
    timers.advance(1.5)
    assert env.recovery._launches._backoff.is_backed_off(agent, 0) is False

    cl_file = claude_path(env.home, env.workspace, env.claude_session)
    k = insert_claimed_chat(db_conn, agent, "Restored")
    append_claude_turn(
        cl_file,
        input_key=k,
        input_text="Restored",
        reply_text="MEIVA_DISPLAY_TO_USER\nRestored reply",
        turn_tag="restored",
    )
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET source_start=0 WHERE agent_id=%s AND seq=0",
            (agent,),
        )
    assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=1.0) == [agent]
    await env.recovery.recover_once()
    assert env.recovery._launches._backoff.is_backed_off(agent, 0) is False

    env.recovery._launches._backoff.record(agent, 0)
    timers.advance(4.0)
    assert env.recovery._launches._backoff.is_backed_off(agent, 0) is True
    timers.advance(1.5)
    assert env.recovery._launches._backoff.is_backed_off(agent, 0) is False


async def test_register_failure_triggers_exponential_unbound_backoff(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    timers = _ManualTimers()
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path, timers=timers)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    cl_file = claude_path(env.home, env.workspace, env.claude_session)
    k = insert_claimed_chat(db_conn, agent, "Prompt")
    append_claude_turn(
        cl_file,
        input_key=k,
        input_text="Prompt",
        reply_text="MEIVA_DISPLAY_TO_USER\nReply",
        turn_tag="reg-fail",
    )
    env.registry.save(
        SessionRecord(
            agent,
            env.claude_session,
            str(env.workspace),
            "claude",
            "2026-12-01T00:00:00+00:00",
            "2026-12-01T00:00:00+00:00",
            "claude_code",
            2,
        )
    )
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET session_id=%s, source_start=0 "
            "WHERE agent_id=%s AND seq=0",
            (env.claude_session, agent),
        )

    orig_register = env.recovery._launches._store.register
    failing_register = AsyncMock(side_effect=StaleSourceError("persistent register conflict"))
    env.recovery._launches._store.register = failing_register
    try:
        assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=1.0) == [agent]
        await env.recovery.recover_once()
        assert failing_register.await_count == 1
        assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=1.0) == []

        timers.advance(4.0)
        assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=1.0) == []
        timers.advance(1.5)
        assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=1.0) == [agent]
        await env.recovery.recover_once()
        assert failing_register.await_count == 2

        timers.advance(9.0)
        assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=1.0) == []
        timers.advance(1.5)
        assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=1.0) == [agent]
    finally:
        env.recovery._launches._store.register = orig_register


async def test_external_drafts_finish_warnings_at_warning_level_with_agent_id(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)
    _ = insert(db_conn, agent)
    inc = await admit_hosted_runtime(
        aops_pool, agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc is not None
    input_key = insert_claimed_chat(db_conn, agent, "Hello")
    drafts = ExternalDrafts(
        aops_pool,
        inc,
        UserDeliveryMode.PREFIX,
        lambda _payload: None,
        None,
        bus=event_bus,
        clock=system_clock(),
    )
    await drafts.observe(TurnStarted("live-1", TurnOrigin.INPUT, (input_key,), 1), env.agy_session)

    orig_ctx = db_conn.execute(
        "SELECT context_id FROM agent_runtime_streams WHERE agent_id=%s", (agent,)
    ).fetchone()
    db_conn.commit()
    assert orig_ctx is not None
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_runtime_streams SET context_id=%s WHERE agent_id=%s", (uuid4(), agent)
        )
    cap_moved = _WarnCapture.start()
    try:
        await drafts.finish(force=True)
    finally:
        cap_moved.stop()
    assert any(
        f"agent {agent}" in msg and "External timeline turn end skipped" in msg
        for msg in cap_moved.messages
    )

    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_runtime_streams SET context_id=%s WHERE agent_id=%s",
            (orig_ctx[0], agent),
        )
    await drafts.observe(TurnStarted("live-2", TurnOrigin.INPUT, (input_key,), 1), env.agy_session)
    assert await settle_hosted_runtime(aops_pool, inc, bus=event_bus)
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agents_meta SET runtime_generation=NULL, runtime_owner=NULL WHERE id=%s",
            (agent,),
        )
    cap_deferred = _WarnCapture.start()
    try:
        await drafts.finish(force=True)
    finally:
        cap_deferred.stop()
    assert any(
        f"agent {agent}" in msg and "External timeline turn end deferred" in msg
        for msg in cap_deferred.messages
    )


async def test_isolated_reserve_and_ensure_current_and_idle_wake(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    cl_file = claude_path(env.home, env.workspace, env.claude_session)
    pre_key = insert_claimed_chat(db_conn, agent, "Pre")
    append_claude_turn(
        cl_file,
        input_key=pre_key,
        input_text="Pre",
        reply_text="MEIVA_DISPLAY_TO_USER\nPre reply",
        turn_tag="pre",
    )
    start_pos = cl_file.stat().st_size
    new_key = insert_claimed_chat(db_conn, agent, "Idle")
    append_claude_turn(
        cl_file,
        input_key=new_key,
        input_text="Idle",
        reply_text="MEIVA_DISPLAY_TO_USER\nIdle reply",
        turn_tag="idle",
    )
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
        _ = db_conn.execute(
            "INSERT INTO runtime_record_bindings "
            "(binding_id,agent_id,epoch,session_id,harness,machine,placement_revision,"
            "process_generation,state,interest) "
            "VALUES (%s,%s,0,NULL,'claude_code',%s,0,1,'compatibility_read_only',FALSE)",
            (uuid4(), agent, MACHINE),
        )

    assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=1.0) == [agent]
    await env.recovery.recover_once()
    await env.settle_publications(agent)
    env.assert_epoch_sealed(
        agent,
        expected_epoch=0,
        expected_replies_in_epoch=1,
        expected_pubs=((0, "Idle reply"),),
    )

    agent2 = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    env.registry.save(
        SessionRecord(
            agent2, env.claude_session, str(env.workspace), "claude", "", "", "claude_code", 2
        )
    )
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET session_id=%s, source_start=%s "
            "WHERE agent_id=%s AND seq=0",
            (env.claude_session, start_pos, agent2),
        )
    _ = insert(db_conn, agent2)
    inc2 = await admit_hosted_runtime(
        aops_pool, agent2, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc2 is not None
    await env.recovery._launches.reserve(inc2, MACHINE, Harness.CLAUDE_CODE)
    assert db_conn.execute(
        "SELECT state, session_id FROM runtime_record_bindings WHERE agent_id=%s AND epoch=0",
        (agent2,),
    ).fetchone() == ("active", env.claude_session)
    db_conn.commit()
    assert await settle_hosted_runtime(aops_pool, inc2, bus=event_bus)


async def test_inactive_stream_skipped_by_wake_recover_and_return_reserve(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    cl_file = claude_path(env.home, env.workspace, env.claude_session)
    legacy_birth = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    legacy_return = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    k = insert_claimed_chat(db_conn, legacy_birth, "Legacy")
    append_claude_turn(
        cl_file,
        input_key=k,
        input_text="Legacy",
        reply_text="MEIVA_DISPLAY_TO_USER\nLegacy reply",
        turn_tag="legacy",
    )
    with db_conn.transaction():
        _ = db_conn.execute("DELETE FROM agent_runtime_streams WHERE agent_id=%s", (legacy_birth,))
        _ = db_conn.execute(
            "UPDATE agent_runtime_streams SET active=FALSE WHERE agent_id=%s",
            (legacy_return,),
        )
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET ended_at=now(), source_end=%s "
            "WHERE agent_id=%s AND seq=0",
            (cl_file.stat().st_size, legacy_return),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs (agent_id,seq,harness,switched_by,started_at,ended_at) "
            "VALUES (%s,1,'antigravity','user',now(),now()), (%s,2,'claude_code','user',now(),NULL)",
            (legacy_return, legacy_return),
        )
    for aid in (legacy_birth, legacy_return):
        env.registry.save(
            SessionRecord(
                aid,
                env.claude_session,
                str(env.workspace),
                "claude",
                "2026-12-01T00:00:00+00:00",
                "2026-12-01T00:00:00+00:00",
                "claude_code",
                1,
            )
        )

    assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=1.0) == []
    await env.recovery.recover_once()
    reg_files = list(env.meiva_home.rglob("*.json"))
    assert len(reg_files) >= 2
    for path in (*reg_files, cl_file):
        path.chmod(0o000)
    cap = _WarnCapture.start()
    try:
        assert await env.recovery._launches.wake_ids(MACHINE, limit=64, interval_s=1.0) == []
        await env.recovery.recover_once()
    finally:
        cap.stop()
        for path in (*reg_files, cl_file):
            path.chmod(0o644)
    assert cap.messages == []
    assert env.recovery._launches._backoff.is_backed_off(legacy_birth, 0) is False
    assert env.recovery._launches._backoff.is_backed_off(legacy_return, 2) is False
    assert db_conn.execute(
        "SELECT count(*) FROM runtime_record_bindings WHERE agent_id = ANY(%s)",
        ([legacy_birth, legacy_return],),
    ).fetchone() == (0,)
    db_conn.commit()

    _ = insert(db_conn, legacy_return)
    inc_ret = await admit_hosted_runtime(
        aops_pool, legacy_return, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc_ret is not None
    await env.recovery._launches.reserve(inc_ret, MACHINE, Harness.CLAUDE_CODE)
    assert db_conn.execute(
        "SELECT count(*) FROM runtime_record_bindings WHERE agent_id=%s", (legacy_return,)
    ).fetchone() == (0,)
    db_conn.commit()
    assert await settle_hosted_runtime(aops_pool, inc_ret, bus=event_bus)


async def test_fresh_agent_without_runtime_stream_still_reserves_launch(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    fresh_agent = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    with db_conn.transaction():
        _ = db_conn.execute("DELETE FROM agent_runtime_streams WHERE agent_id=%s", (fresh_agent,))
    _ = insert(db_conn, fresh_agent)
    inc_fresh = await admit_hosted_runtime(
        aops_pool, fresh_agent, MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc_fresh is not None
    await env.recovery._launches.reserve(inc_fresh, MACHINE, Harness.CLAUDE_CODE)
    assert db_conn.execute(
        "SELECT state, session_id FROM runtime_record_bindings WHERE agent_id=%s AND epoch=0",
        (fresh_agent,),
    ).fetchone() == ("launch_pending", None)
    db_conn.commit()
    assert await settle_hosted_runtime(aops_pool, inc_fresh, bus=event_bus)


async def test_unbound_backoff_avoids_head_of_line_starvation(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    timers = _ManualTimers()
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path, timers=timers)
    cl_file = claude_path(env.home, env.workspace, env.claude_session)
    low_a = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    low_b = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    high_ready = create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)
    k = insert_claimed_chat(db_conn, high_ready, "Healthy")
    append_claude_turn(
        cl_file,
        input_key=k,
        input_text="Healthy",
        reply_text="MEIVA_DISPLAY_TO_USER\nHealthy reply",
        turn_tag="healthy",
    )
    env.registry.save(
        SessionRecord(
            high_ready,
            env.claude_session,
            str(env.workspace),
            "claude",
            "2026-12-01T00:00:00+00:00",
            "2026-12-01T00:00:00+00:00",
            "claude_code",
            1,
        )
    )
    assert await env.recovery._launches.wake_ids(MACHINE, limit=1, interval_s=1.0) == []
    assert env.recovery._launches._backoff.is_backed_off(low_a, 0) is True
    assert await env.recovery._launches.wake_ids(MACHINE, limit=1, interval_s=1.0) == []
    assert env.recovery._launches._backoff.is_backed_off(low_b, 0) is True
    assert await env.recovery._launches.wake_ids(MACHINE, limit=1, interval_s=1.0) == [high_ready]
    await env.recovery.recover_once()
    assert db_conn.execute(
        "SELECT state, session_id FROM runtime_record_bindings WHERE agent_id=%s AND epoch=0",
        (high_ready,),
    ).fetchone() == ("active", env.claude_session)
    db_conn.commit()
