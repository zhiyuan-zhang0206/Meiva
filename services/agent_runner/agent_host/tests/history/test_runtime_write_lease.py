import asyncio
from functools import partial
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import empty_checkpoint
from psycopg_pool import AsyncConnectionPool

from agent.checkpoint import flush_checkpoint
from agent.db import claim_inbound_batch
from agent.ownership.hosted import (
    PreparedRecordActivation,
    admit_hosted_runtime,
    apply_hosted_lifecycle,
    settle_hosted_runtime,
    stamp_turn_fatal,
)
from agent.ownership.inbound import RuntimeOwnershipLostError, lock_inbound_owner
from agent.ownership.tests.ownership_support import insert
from agent.runtime.native.checkpoint import PooledPostgresSaver
from agent.runtime.turn_stamp import persist_last_active
from agent.startup import consume_claimed_inbounds
from base.agents.context import MeivaContext
from base.agents.history.checkpoint import attach_trace_to_checkpoint
from base.agents.history.delta_read_compat import bind_checkpoint_incarnation
from base.agents.incarnation.write_lease import (
    begin_locked_runtime_write,
    lock_owner,
    runtime_write_is_current,
)
from base.agents.recovery.breaker import record_permanent_reject_turn
from base.clock.tests.fakes import system_clock
from base.clock.tests.seeded_rng import seeded_rng
from base.cluster import inbound_channel
from base.db import Database
from base.db.protocols import AsyncConnectionLike
from base.db.tests.identity_rows import create_agent
from base.db.transaction import async_write_transaction
from base.deploy.schema.tests.migration_support import without_write_lease
from base.events.live.bus import EventBus
from base.events.tests.async_pubsub_view import async_messages
from base.lm.harness import RegistrationStore, UnsolicitedOutput
from base.native_process.runtime_incarnation import (
    RuntimeIncarnation,
    RuntimeWriteLease,
    StaleIncarnationError,
)
from base.telemetry.audit_events import prepare_event_log, record_audit_standalone_async
from services.agent_runner.agent_host.daemon import build_checkpointer
from services.agent_runner.agent_host.runtime import HarnessSessions, record_harness_exit
from services.agent_runner.agent_host.scheduling.admission import (
    AdmissionAttempts,
    ReadAdmissionRecord,
)

_MACHINE = "lease-test"


def _agent(conn: psycopg.Connection, *, harness: str = "meiva") -> int:
    agent = create_agent(conn)
    with conn.transaction():
        _ = conn.execute(
            "INSERT INTO agents_meta (id, status, machine, harness) VALUES (%s, 'idling', %s, %s) "
            "ON CONFLICT (id) DO UPDATE SET machine = EXCLUDED.machine, harness = EXCLUDED.harness",
            (agent, _MACHINE, harness),
        )
        _ = conn.execute(
            "INSERT INTO agent_harness_epochs (agent_id, seq, harness, switched_by) "
            "VALUES (%s, 0, %s, 'birth') ON CONFLICT (agent_id, seq) DO UPDATE SET harness=EXCLUDED.harness",
            (agent, harness),
        )
    _ = insert(conn, agent)
    return agent


@pytest.mark.parametrize("handoff", ["park", "restart", "takeover"])
async def test_old_callback_keeps_its_lease_after_regrant(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    handoff: str,
) -> None:
    agent = _agent(db_conn)
    owner = uuid4()
    a = await admit_hosted_runtime(aops_pool, agent, _MACHINE, owner, db=database)
    assert a is not None and a.write_lease is not None and a.write_lease.epoch == 0
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE inbound_messages SET status='done' WHERE agent_id=%s",
            (agent,),
        )
    saver = PooledPostgresSaver.from_pool(aops_pool, expected_owner=owner, machine=_MACHINE)
    a_config = bind_checkpoint_incarnation(
        {"configurable": {"thread_id": str(agent), "checkpoint_ns": ""}}, a
    )
    a_saved = await saver.aput(a_config, empty_checkpoint(), {"source": "input", "step": -1}, {})
    if handoff == "restart":
        with db_conn.transaction():
            _ = db_conn.execute(
                "INSERT INTO inbound_messages (agent_id, content, kind, source, status) "
                "VALUES (%s, '', 'restart', 'user', 'claimed')",
                (agent,),
            )
        assert await apply_hosted_lifecycle(aops_pool, a, resume_turn=False) is not None
        assert db_conn.execute(
            "SELECT write_lease_id IS NULL, runtime_activation_version FROM agents_meta WHERE id=%s",
            (agent,),
        ).fetchone() == (True, 1)
        db_conn.commit()
        await _reject_unbound_writes(aops_pool, saver, agent)
    elif handoff == "park":
        assert await settle_hosted_runtime(aops_pool, a, bus=event_bus)

    next_owner = uuid4() if handoff == "takeover" else owner
    fresh = insert(db_conn, agent)
    b = await admit_hosted_runtime(aops_pool, agent, _MACHINE, next_owner, db=database)
    assert b is not None and b.write_lease is not None
    assert a.write_lease.id != b.write_lease.id
    assert (a.generation == b.generation) == (handoff == "park")
    assert [row.id for row in await claim_inbound_batch(aops_pool, agent, incarnation=b)] == [fresh]
    await _reject_old_writes(a, saver, a_saved, aops_pool, event_bus)
    await _accept_new_writes(a, b, saver, a_saved, db_conn, aops_pool, event_bus)


async def _reject_unbound_writes(
    pool: AsyncConnectionPool, saver: PooledPostgresSaver, agent: int
) -> None:
    config: RunnableConfig = {"configurable": {"thread_id": str(agent), "checkpoint_ns": ""}}
    with pytest.raises(StaleIncarnationError):
        _ = await saver.aput(config, empty_checkpoint(), {"source": "input", "step": -1}, {})
    with pytest.raises(RuntimeOwnershipLostError):
        async with async_write_transaction(pool) as conn:
            await lock_inbound_owner(conn, agent, incarnation=None)


async def _accept_new_writes(
    a: RuntimeIncarnation,
    b: RuntimeIncarnation,
    saver: PooledPostgresSaver,
    a_saved: RunnableConfig,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
) -> None:
    agent = b.agent_id
    await consume_claimed_inbounds(aops_pool, agent, incarnation=b, unknown_execution=True)
    assert db_conn.execute(
        "SELECT status FROM inbound_messages WHERE agent_id=%s AND kind='chat' AND status <> 'done'",
        (agent,),
    ).fetchone() == ("claimed",)
    assert db_conn.execute(
        "SELECT last_message_text, harness_exit_code FROM agents_meta WHERE id=%s", (agent,)
    ).fetchone() == (None, None)
    assert db_conn.execute(
        "SELECT count(*) FROM audit_events WHERE agent_id=%s AND event_name='compact'", (agent,)
    ).fetchone() == (0,)
    await persist_last_active(
        MeivaContext(ops_pool=aops_pool, original_incarnation=b), agent, "fresh"
    )
    assert db_conn.execute(
        "SELECT last_message_text FROM agents_meta WHERE id=%s", (agent,)
    ).fetchone() == ("fresh",)

    b_saved = await saver.aput(
        bind_checkpoint_incarnation(a_saved, b),
        empty_checkpoint(),
        {"source": "loop", "step": 0},
        {},
    )
    await saver.aput_writes(b_saved, [("test", "fresh")], "fresh")
    assert db_conn.execute(
        "SELECT task_id FROM checkpoint_writes WHERE thread_id=%s", (str(agent),)
    ).fetchall() == [("fresh",)]
    checkpoint_id = str(b_saved.get("configurable", {})["checkpoint_id"])
    await attach_trace_to_checkpoint(aops_pool, str(agent), checkpoint_id, "stale", incarnation=a)
    await attach_trace_to_checkpoint(aops_pool, str(agent), checkpoint_id, "fresh", incarnation=b)
    assert db_conn.execute(
        "SELECT metadata->>'trace_id' FROM checkpoints WHERE thread_id=%s AND checkpoint_id=%s",
        (str(agent), checkpoint_id),
    ).fetchone() == ("fresh",)
    async with async_write_transaction(aops_pool) as conn:
        await lock_inbound_owner(conn, agent, incarnation=b)
    assert await settle_hosted_runtime(aops_pool, b, bus=event_bus)


async def _reject_old_writes(
    a: RuntimeIncarnation,
    saver: PooledPostgresSaver,
    a_saved: RunnableConfig,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
) -> None:
    agent = a.agent_id
    with pytest.raises(StaleIncarnationError):
        _ = await saver.aput(a_saved, empty_checkpoint(), {"source": "loop", "step": 0}, {})
    with pytest.raises(StaleIncarnationError):
        await saver.aput_writes(a_saved, [("test", "late")], "late")
    with pytest.raises(RuntimeOwnershipLostError):
        await consume_claimed_inbounds(aops_pool, agent, incarnation=a, unknown_execution=True)
    assert not await settle_hosted_runtime(aops_pool, a, bus=event_bus)
    assert not (await stamp_turn_fatal(aops_pool, a)).applied
    with pytest.raises(StaleIncarnationError):
        _ = await record_permanent_reject_turn(aops_pool, agent, "billing", incarnation=a)
    await record_audit_standalone_async(
        aops_pool,
        prepare_event_log(event_type="compact", agent_id=agent, source="system", payload={}),
        authorize=partial(runtime_write_is_current, agent, a),
    )
    await persist_last_active(
        MeivaContext(ops_pool=aops_pool, original_incarnation=a), agent, "stale"
    )
    await record_harness_exit(aops_pool, agent, 77, a)


async def test_saver_waits_on_owner_before_locking_checkpoint_tables(
    adb_conn: psycopg.AsyncConnection,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> None:
    agent = _agent(db_conn)
    owner = uuid4()
    a = await admit_hosted_runtime(aops_pool, agent, _MACHINE, owner, db=database)
    assert a is not None and a.write_lease is not None
    saver = PooledPostgresSaver.from_pool(aops_pool, expected_owner=owner, machine=_MACHINE)
    config = bind_checkpoint_incarnation(
        {"configurable": {"thread_id": str(agent), "checkpoint_ns": ""}}, a
    )
    async with asyncio.TaskGroup() as tasks, adb_conn.transaction():
        app_name = await (await adb_conn.execute("SHOW application_name")).fetchone()
        assert app_name is not None and isinstance(app_name[0], str)
        baseline = app_name[0]
        assert await lock_owner(adb_conn, agent) is not None
        task = tasks.create_task(_attempt_checkpoint(saver, config))
        async with asyncio.timeout(10):
            while True:
                with db_conn.transaction():
                    blocked = db_conn.execute(
                        "SELECT waiter.pid, waiter.application_name, blocker.application_name "
                        "FROM pg_stat_activity waiter CROSS JOIN pg_stat_activity blocker "
                        "WHERE blocker.pid=%s AND blocker.pid = ANY(pg_blocking_pids(waiter.pid))",
                        (adb_conn.info.backend_pid,),
                    ).fetchone()
                    if blocked is not None:
                        assert f" lock={agent}:_" in blocked[1]
                        assert (
                            blocked[2]
                            == (
                                f"{baseline} lock={agent}:test_saver_waits_on_owner_before_locking_checkpoint_tables"
                            )[:63]
                        )
                        assert db_conn.execute(
                            "SELECT count(*) FROM pg_locks WHERE pid=%s AND granted AND "
                            "relation IN ('checkpoints'::regclass, 'checkpoint_blobs'::regclass, "
                            "'checkpoint_writes'::regclass)",
                            (blocked[0],),
                        ).fetchone() == (0,)
                        break
                await asyncio.sleep(0.01)
        _ = await adb_conn.execute(
            "UPDATE agents_meta SET write_lease_id=gen_random_uuid() WHERE id=%s", (agent,)
        )
    assert task.result()
    assert await (await adb_conn.execute("SHOW application_name")).fetchone() == (baseline,)


async def _attempt_checkpoint(saver: PooledPostgresSaver, config: RunnableConfig) -> bool:
    with pytest.raises(StaleIncarnationError):
        _ = await saver.aput(config, empty_checkpoint(), {"source": "input", "step": -1}, {})
    return True


async def test_old_schema_admits_and_explicit_forward_apply_activates_lease(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, database: Database
) -> None:
    agent = _agent(db_conn)
    owner = uuid4()
    with without_write_lease(db_conn):
        a = await admit_hosted_runtime(aops_pool, agent, _MACHINE, owner, db=database)
        assert a is not None and a.write_lease is None
        saver = PooledPostgresSaver.from_pool(aops_pool, expected_owner=owner, machine=_MACHINE)
        config = bind_checkpoint_incarnation(
            {"configurable": {"thread_id": str(agent), "checkpoint_ns": ""}}, a
        )
        saved = await saver.aput(config, empty_checkpoint(), {"source": "input", "step": -1}, {})
    b = await admit_hosted_runtime(aops_pool, agent, _MACHINE, owner, db=database)
    assert b is not None and b.write_lease is not None and a.generation == b.generation
    with pytest.raises(StaleIncarnationError):
        await saver.aput_writes(saved, [("test", "legacy")], "legacy")
    await saver.aput_writes(bind_checkpoint_incarnation(saved, b), [("test", "fenced")], "fenced")


async def test_buffered_checkpoint_flush_uses_original_lease(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, database: Database
) -> None:
    agent = _agent(db_conn)
    owner = uuid4()
    a = await admit_hosted_runtime(aops_pool, agent, _MACHINE, owner, db=database)
    assert a is not None
    saver = await build_checkpointer(aops_pool, checkpoint_interval=100, expected_owner=owner)
    config: RunnableConfig = {"configurable": {"thread_id": str(agent), "checkpoint_ns": ""}}
    _ = await saver.aput(
        bind_checkpoint_incarnation(config, a),
        empty_checkpoint(),
        {"source": "loop", "step": 1},
        {},
    )
    b = await admit_hosted_runtime(aops_pool, agent, _MACHINE, owner, db=database)
    assert b is not None
    with pytest.raises(StaleIncarnationError):
        await saver.aput_writes(bind_checkpoint_incarnation(config, a), [("value", 1)], "late")
    with pytest.raises(StaleIncarnationError):
        _ = await saver.aput(
            bind_checkpoint_incarnation(config, a),
            empty_checkpoint(),
            {"source": "loop", "step": 2},
            {},
        )
    with pytest.raises(StaleIncarnationError):
        await flush_checkpoint(saver, agent, incarnation=a)
    checkpoint = empty_checkpoint()
    _ = await saver.aput(
        bind_checkpoint_incarnation(config, b), checkpoint, {"source": "loop", "step": 1}, {}
    )
    await flush_checkpoint(saver, agent, incarnation=b)
    assert db_conn.execute(
        "SELECT checkpoint_id FROM checkpoints WHERE thread_id=%s", (str(agent),)
    ).fetchall() == [(checkpoint["id"],)]


async def test_same_lease_fails_when_current_session_binding_changes(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, database: Database
) -> None:
    agent = _agent(db_conn)
    owner = uuid4()
    a = await admit_hosted_runtime(aops_pool, agent, _MACHINE, owner, db=database)
    assert a is not None and a.write_lease is not None
    with db_conn.transaction():
        _ = db_conn.execute("SELECT id FROM agents_meta WHERE id=%s FOR UPDATE", (agent,))
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET session_id='new-binding' "
            "WHERE agent_id=%s AND ended_at IS NULL",
            (agent,),
        )
    with pytest.raises(RuntimeOwnershipLostError):
        async with async_write_transaction(aops_pool) as conn:
            await lock_inbound_owner(conn, agent, incarnation=a)
    b = await admit_hosted_runtime(aops_pool, agent, _MACHINE, owner, db=database, resident=a)
    assert b is not None and b.write_lease is not None
    assert b.write_lease.session_id == "new-binding"
    assert b.write_lease.id != a.write_lease.id


@pytest.mark.parametrize("changed", ["unchanged", "inactive", "session"])
async def test_resident_admission_samples_only_when_current_proof_needs_it(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    changed: str,
) -> None:
    agent, owner = _agent(db_conn, harness="claude_code"), uuid4()
    sampled: list[int] = []
    bound: list[RuntimeWriteLease] = []

    async def bind(_: AsyncConnectionLike, agent_id: int, lease: RuntimeWriteLease) -> None:
        assert agent_id == agent
        bound.append(lease)

    def prepare(agent_id: int, machine: str) -> ReadAdmissionRecord:
        assert machine == _MACHINE

        async def sample() -> PreparedRecordActivation:
            sampled.append(agent_id)
            return PreparedRecordActivation(bind, lambda: None, lambda: None)

        return sample

    attempts = AdmissionAttempts(
        seeded_rng(), aops_pool, home=tmp_path, prepare_admitted_record=prepare
    )
    first = await attempts.claim(agent, _MACHINE, owner, db=database, resident=None)
    assert first is not None and sampled == [agent] and bound == [first.write_lease]
    assert await settle_hosted_runtime(aops_pool, first, bus=event_bus)
    with db_conn.transaction():
        if changed == "inactive":
            _ = db_conn.execute(
                "UPDATE agent_runtime_streams SET active=FALSE WHERE agent_id=%s", (agent,)
            )
        elif changed == "session":
            _ = db_conn.execute(
                "UPDATE agent_harness_epochs SET session_id='next-session' WHERE agent_id=%s",
                (agent,),
            )

    second = await attempts.claim(agent, _MACHINE, owner, db=database, resident=first)
    assert second is not None and second.write_lease is not None
    assert len(sampled) == (1 if changed == "unchanged" else 2)
    assert len(bound) == (2 if changed == "inactive" else 1)
    if changed == "session":
        assert second.write_lease != first.write_lease
        assert second.write_lease.session_id == "next-session"
    else:
        assert second == first
    assert db_conn.execute(
        "SELECT count(*) FROM audit_events WHERE agent_id=%s AND attributes ? 'admission_attempt_id'",
        (agent,),
    ).fetchone() == (2,)


async def test_admission_file_verification_leaves_owner_unlocked(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> None:
    agent = _agent(db_conn, harness="claude_code")
    verified = False

    def verify() -> None:
        nonlocal verified
        with db_conn.transaction():
            _ = db_conn.execute("SET LOCAL lock_timeout = '250ms'")
            row = db_conn.execute(
                "SELECT status FROM agents_meta WHERE id=%s FOR UPDATE", (agent,)
            ).fetchone()
        assert row == ("idling",)
        verified = True

    async def bind(_: AsyncConnectionLike, agent_id: int, lease: RuntimeWriteLease) -> None:
        assert agent_id == agent and lease.epoch == 0

    incarnation = await admit_hosted_runtime(
        aops_pool,
        agent,
        _MACHINE,
        uuid4(),
        db=database,
        prepared_record=PreparedRecordActivation(bind, verify, lambda: None),
    )
    assert incarnation is not None and verified


async def test_revoked_bridge_callback_cannot_insert_or_wake(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    agent = _agent(db_conn)
    boot = uuid4()
    a = await admit_hosted_runtime(aops_pool, agent, _MACHINE, boot, db=database)
    assert a is not None and a.write_lease is not None
    assert await settle_hosted_runtime(aops_pool, a, bus=event_bus)
    b = await admit_hosted_runtime(aops_pool, agent, _MACHINE, boot, db=database)
    assert b is not None and b.write_lease is not None
    assert a.generation == b.generation and a.write_lease.id != b.write_lease.id
    with db_conn.transaction():
        _ = db_conn.execute("DELETE FROM inbound_messages WHERE agent_id=%s", (agent,))

    async with event_bus.open_async_redis() as client, client.pubsub() as tap:  # pyright: ignore[reportUnknownMemberType]
        await tap.subscribe(inbound_channel(agent, event_bus.channel))
        messages = async_messages(tap)
        assert await messages.get_message(timeout=1.0) is not None

        for incarnation, content in ((a, "late output"), (b, "current output")):
            sessions = HarnessSessions(
                RegistrationStore(tmp_path),
                record_exit=partial(record_harness_exit, aops_pool),
                clock=system_clock(),
            )
            await sessions.start()
            try:
                sessions.notify(
                    incarnation,
                    UnsolicitedOutput(source="test", text=content),
                    db=database,
                    bus=event_bus,
                )
            finally:
                await sessions.aclose()
            rows = db_conn.execute(
                "SELECT id, content, kind, source, status FROM inbound_messages WHERE agent_id=%s",
                (agent,),
            ).fetchall()
            db_conn.commit()
            wake = await messages.get_message(ignore_subscribe_messages=True, timeout=0.3)
            if incarnation == a:
                assert rows == [] and wake is None
            else:
                assert len(rows) == 1 and rows[0][1:] == (
                    content,
                    "chat",
                    "system:harness",
                    "pending",
                )
                assert wake is not None and int(str(wake["data"])) == rows[0][0]


async def test_begin_locked_runtime_write_restores_work_settings_on_poisoned_session(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> None:
    agent = _agent(db_conn)
    owner = uuid4()
    incarnation = await admit_hosted_runtime(aops_pool, agent, _MACHINE, owner, db=database)
    assert incarnation is not None and incarnation.write_lease is not None

    notices: list[psycopg.errors.Diagnostic] = []
    async with aops_pool.connection() as conn:
        conn.add_notice_handler(notices.append)
        try:
            _ = await conn.execute("SET search_path = nowhere")
            _ = await conn.execute("SET statement_timeout = 0")
            await begin_locked_runtime_write(conn, incarnation, lock_timeout="2s")
            try:
                assert conn.info.transaction_status == psycopg.pq.TransactionStatus.INTRANS
                row = await (
                    await conn.execute(
                        "SELECT current_setting('search_path'), "
                        "current_setting('statement_timeout'), "
                        "current_setting('lock_timeout')"
                    )
                ).fetchone()
                assert row == ('"$user", public', "1min", "2s")
            finally:
                await conn.rollback()
        finally:
            conn.remove_notice_handler(notices.append)
    assert [n for n in notices if n.sqlstate == "25P01"] == []


@pytest.mark.parametrize("locked_relation", ["owner", "route"])
async def test_completed_turn_stamp_preserves_state_when_owner_or_route_is_busy(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    locked_relation: str,
) -> None:
    busy, available = _agent(db_conn), _agent(db_conn)
    first = await admit_hosted_runtime(aops_pool, busy, _MACHINE, uuid4(), db=database)
    second = await admit_hosted_runtime(aops_pool, available, _MACHINE, uuid4(), db=database)
    assert first is not None and second is not None
    first_ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=first)
    second_ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=second)
    stamp = "SELECT last_message_text,last_turn_fatal_reason FROM agents_meta WHERE id=%s"
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agents_meta SET last_turn_fatal_at=now(), last_turn_fatal_reason='prior error' "
            "WHERE id=%s",
            (busy,),
        )

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        with db_conn.transaction():
            if locked_relation == "owner":
                _ = db_conn.execute("SELECT id FROM agents_meta WHERE id=%s FOR UPDATE", (busy,))
            else:
                _ = db_conn.execute(
                    "SELECT seq FROM agent_harness_epochs WHERE agent_id=%s AND ended_at IS NULL FOR UPDATE",
                    (busy,),
                )
            _ = tasks.create_task(persist_last_active(first_ctx, busy, "completed after release"))
            async with aops_pool.connection() as observer:
                while True:
                    waited = await observer.execute(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                        "WHERE wait_event_type='Lock' AND %s=ANY(pg_blocking_pids(pid)))",
                        (db_conn.info.backend_pid,),
                    )
                    if await waited.fetchone() == (True,):
                        break
                    await asyncio.sleep(0.005)
            await persist_last_active(second_ctx, available, "50% complete")
            assert db_conn.execute(stamp, (busy,)).fetchone() == (None, "prior error")
            assert db_conn.execute(stamp, (available,)).fetchone() == ("50% complete", None)

    assert db_conn.execute(stamp, (busy,)).fetchone() == ("completed after release", None)
