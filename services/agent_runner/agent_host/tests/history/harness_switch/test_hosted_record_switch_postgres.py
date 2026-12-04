from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from json import loads
from pathlib import Path
from typing import LiteralString
from unittest.mock import AsyncMock
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from agent.db import claim_inbound_batch
from agent.ownership.hosted import (
    LifecycleApplyAttempt,
    PreparedHarnessSwitch,
    admit_hosted_runtime,
)
from agent.ownership.tests.ownership_support import insert
from base.agents.epochs.session_facts import record_session_creation, session_is_blocked
from base.agents.incarnation.restart_transition import RestartTransition
from base.agents.messages.harness_input_key import INPUT_KEY_FIELD
from base.agents.runtime_events.boundaries import dangling_turns
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock.tests.fakes import system_clock
from base.db import Database
from base.db.protocols import AsyncConnectionLike
from base.db.tests.lost_ack import AsyncLostAckPool
from base.events.live.bus import EventBus
from base.lm.harness import TextBlockCompleted, TextDelta, TurnStarted
from base.lm.harness.antigravity.transcript.input_store import inputs_path
from base.lm.harness.process import HarnessProcessExit, PsutilChildProbe
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.log.tests.log_records import LogRecords
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.lifecycle.shells import apply_lifecycle_command
from services.agent_runner.agent_host.scheduling.record_recovery.store import StaleSourceError
from services.agent_runner.agent_host.tests.history.harness_switch.switch_recovery_support import (
    MACHINE,
    SwitchEnv,
    agy_path,
    claude_path,
    completed_event,
    create_stream_agent,
)
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts

_RECORDINGS = Path(__file__).resolve().parents[6] / "tests/fixtures/runtime_timeline/recorded"
_CLAUDE = Harness.CLAUDE_CODE
_AGY = Harness.ANTIGRAVITY


def _recorded_reply(harness: Harness) -> str:
    path = _RECORDINGS / harness.value / "bridge.jsonl"
    return loads(path.read_text().splitlines()[-1])["event"]["text"]


async def _admit(env: SwitchEnv, agent: int) -> RuntimeIncarnation:
    _ = insert(env.db_conn, agent)
    owner = await admit_hosted_runtime(
        env.aops_pool, agent, MACHINE, uuid4(), db=env.database, home=env.meiva_home
    )
    assert owner is not None
    return owner


async def _stage_recording(
    env: SwitchEnv, owner: RuntimeIncarnation, harness: Harness
) -> tuple[Path, bytes]:
    assert await env.recovery.before_turn(owner, harness)
    source = _RECORDINGS / harness.value
    frames = [loads(line) for line in (source / "bridge.jsonl").read_text().splitlines()]
    turn = TurnStarted(**frames[0]["event"])
    session_id = frames[-1]["event"]["session_id"]
    agent = owner.agent_id
    stamp = datetime.now(UTC).isoformat()
    await record_session_creation(env.aops_pool, owner, session_id)
    env.registry.save(
        SessionRecord(
            agent,
            session_id,
            str(env.workspace),
            "test-model",
            stamp,
            stamp,
            harness.value,
            1,
        )
    )
    match harness:
        case Harness.CLAUDE_CODE:
            record = claude_path(env.home, env.workspace, session_id)
        case Harness.ANTIGRAVITY:
            record = agy_path(env.home, session_id)
        case Harness.CODEX:
            record = (
                env.home
                / ".codex"
                / "sessions"
                / "2026"
                / "12"
                / "04"
                / f"rollout-2026-12-04T08-17-15-{session_id}.jsonl"
            )
        case Harness.MEIVA:
            raise ValueError("The CLI recording fixture requires an external harness")
    record.parent.mkdir(parents=True, exist_ok=True)
    _ = record.write_bytes(b"")
    await env.recovery.recover(owner)
    with env.db_conn.transaction():
        _ = env.db_conn.execute(
            """
            INSERT INTO inbound_messages (agent_id,content,kind,source,status,claimed_at,payload)
            VALUES (%s,'Recorded timeline request','chat','user','claimed',now(),%s)
            """,
            (agent, Jsonb({INPUT_KEY_FIELD: turn.keys[0]})),
        )
    drafts = ExternalDrafts(
        env.aops_pool,
        owner,
        UserDeliveryMode.NAIVE,
        lambda _: None,
        None,
        bus=env.event_bus,
        clock=system_clock(),
    )
    await drafts.observe(turn, session_id)
    if harness is _AGY:
        _ = inputs_path(record).write_bytes((source / "meiva-inputs.jsonl").read_bytes())
    return record, (source / "record.jsonl").read_bytes()


class SimulatedHostCrashError(RuntimeError):
    pass


async def _switch(
    env: SwitchEnv,
    owner: RuntimeIncarnation,
    harness: Harness,
    *,
    final_write: tuple[Path, bytes] | None = None,
    exit_timeout: bool = False,
    crash_in_transaction: bool = False,
    enqueue: bool = True,
    abandon: Callable[[int], None] | None = None,
    lost_commit_ack: bool = False,
    force_exit: Callable[[int], Awaitable[bool]] | None = None,
    stage_timeout: float | None = None,
    after_sample: Callable[[], None] | None = None,
) -> int:
    if enqueue:
        with env.db_conn.transaction():
            _ = env.db_conn.execute(
                """
                INSERT INTO inbound_messages(agent_id,content,kind,source,payload)
                VALUES (%s,'Switch test','restart','user',%s)
                """,
                (owner.agent_id, Jsonb(RestartTransition(harness.value, {}).payload())),
            )
    [command] = await claim_inbound_batch(
        env.aops_pool,
        owner.agent_id,
        incarnation=owner,
        deliverable_by_harness=True,
    )

    async def join(agent_id: int) -> None:
        assert agent_id == owner.agent_id
        if exit_timeout:
            await asyncio.Event().wait()
        if final_write is not None:
            path, data = final_write
            _ = path.write_bytes(data)

    prepare_switch = partial(
        env.recovery.switch_writer.prepare,
        owner,
        join,
        stage_timeout if stage_timeout is not None else (0.05 if exit_timeout else 10.0),
        system_clock().now,
        abandon=abandon,
        force_exit=force_exit,
    )

    async def prepare(command_id: int, old: str, target: str | None) -> PreparedHarnessSwitch:
        prepared = await prepare_switch(command_id, old, target)
        if after_sample is not None:
            after_sample()
        if not crash_in_transaction:
            return prepared

        async def crash(conn: AsyncConnectionLike) -> None:
            assert prepared.commit is not None
            await prepared.commit(conn)
            assert await (
                await conn.execute(
                    "SELECT epoch FROM agent_runtime_streams WHERE agent_id=%s", (owner.agent_id,)
                )
            ).fetchone() == (1,)
            raise SimulatedHostCrashError

        return PreparedHarnessSwitch(prepared.extents, crash)

    faults = AsyncLostAckPool(env.aops_pool, fail_readback=True, lose_on=2)
    assert (
        await apply_lifecycle_command(
            faults if lost_commit_ack else env.aops_pool,
            owner,
            bus=env.event_bus,
            resume_turn=False,
            home=env.meiva_home,
            attempt=LifecycleApplyAttempt(command.id),
            prepare=prepare,
        )
        == "restart"
    )
    if lost_commit_ack:
        assert faults.lost and faults.readback_failed
    return command.id


@pytest.mark.parametrize("targets", [(_AGY,), (_AGY, _CLAUDE), (_AGY, _CLAUDE, _AGY, _CLAUDE)])
@pytest.mark.parametrize("activate_second", [True, False])
async def test_switch_seals_recorded_tail_and_commits_the_new_scope(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    targets: tuple[Harness, ...],
    activate_second: bool,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=_CLAUDE, mode=UserDeliveryMode.NAIVE)
    owner = await _admit(env, agent)
    final_write = await _stage_recording(env, owner, _CLAUDE)
    for epoch, target in enumerate(targets, start=1):
        _ = await _switch(env, owner, target, final_write=final_write)
        with db_conn.transaction():
            assert db_conn.execute(
                "SELECT e.seq,s.epoch,e.harness,b.harness FROM agent_harness_epochs e "
                "JOIN agent_runtime_streams s USING (agent_id) "
                "JOIN runtime_record_bindings b ON (b.agent_id,b.epoch)=(e.agent_id,e.seq) "
                "WHERE e.agent_id=%s AND e.ended_at IS NULL AND b.state IN ('active','launch_pending')",
                (agent,),
            ).fetchall() == [(epoch, epoch, target.value, target.value)]
            assert db_conn.execute(
                "SELECT kind FROM agent_runtime_events WHERE agent_id=%s AND epoch=%s ORDER BY seq",
                (agent, epoch),
            ).fetchall() == [("harness_switch",)]
            assert db_conn.execute(
                "SELECT count(*) FROM runtime_record_bindings WHERE agent_id=%s AND epoch<%s "
                "AND state IN ('active','launch_pending')",
                (agent, epoch),
            ).fetchone() == (0,)
        await env.settle_publications(agent)
        assert env.read_publications_via_prod_reader(agent, UserDeliveryMode.NAIVE) == [
            (0, _recorded_reply(_CLAUDE)),
            *([(1, _recorded_reply(_AGY))] if activate_second and epoch >= 2 else []),
        ]
        if epoch < len(targets) or (epoch == 1 and activate_second):
            owner = await _admit(env, agent)
        final_write = (
            await _stage_recording(env, owner, target) if epoch == 1 and activate_second else None
        )


@pytest.mark.parametrize("lost_commit_ack", [False, True])
async def test_exit_timeout_commits_switch_and_records_gap(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    lost_commit_ack: bool,
    loguru_records: LogRecords,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=_CLAUDE, mode=UserDeliveryMode.NAIVE)
    owner = await _admit(env, agent)
    path, data = await _stage_recording(env, owner, _CLAUDE)
    _ = path.write_bytes(data)
    abandoned: list[int] = []
    command = await _switch(
        env,
        owner,
        _AGY,
        exit_timeout=True,
        abandon=abandoned.append,
        lost_commit_ack=lost_commit_ack,
    )
    [gap] = loguru_records.extras(level="WARNING", event="runtime_harness_switch_gap")
    assert (gap["agent_id"], gap["epoch"], gap["command_id"], gap["committed_cut"]) == (
        agent,
        0,
        command,
        0,
    )
    assert abandoned == [agent]
    replacement = await _admit(env, agent)
    assert replacement.write_lease is not None and replacement.write_lease.epoch == 1
    with db_conn.transaction():
        assert db_conn.execute(
            "SELECT epoch,kind,fact_code FROM agent_runtime_events WHERE agent_id=%s "
            "AND kind IN ('harness_switch','history_gap') ORDER BY seq",
            (agent,),
        ).fetchall() == [(1, "harness_switch", None), (1, "history_gap", 2)]
        assert db_conn.execute(
            "SELECT b.state,w.range_end FROM runtime_record_bindings b "
            "JOIN runtime_source_watermarks w USING (binding_id) WHERE b.agent_id=%s AND b.epoch=0",
            (agent,),
        ).fetchone() == ("sealed", 0)
    session = env.registry.load(agent, harness=_CLAUDE.value)
    assert session is not None
    registry_after_restart = FileSessionRegistry(env.registry.root)
    reopened = registry_after_restart.load(agent, harness=_CLAUDE.value)
    assert reopened is not None and reopened.session_id == session.session_id
    assert await session_is_blocked(aops_pool, agent, _CLAUDE.value, session.session_id)
    _ = await _switch(env, replacement, _CLAUDE)
    with db_conn.transaction():
        assert db_conn.execute(
            "SELECT session_id,state FROM runtime_record_bindings WHERE agent_id=%s AND epoch=2",
            (agent,),
        ).fetchone() == (None, "launch_pending")


async def test_switch_confirms_forced_process_exit_before_draining(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=_CLAUDE, mode=UserDeliveryMode.NAIVE)
    owner = await _admit(env, agent)
    record, data = await _stage_recording(env, owner, _CLAUDE)
    _ = record.write_bytes(data)
    process = await asyncio.create_subprocess_exec("sleep", "60")
    exit_proof = HarnessProcessExit(process.pid, PsutilChildProbe())

    async def force_exit(agent_id: int) -> bool:
        assert agent_id == agent
        await asyncio.to_thread(exit_proof.force)
        _ = await process.wait()
        return await asyncio.to_thread(exit_proof.confirmed)

    try:
        _ = await _switch(
            env, owner, _AGY, exit_timeout=True, force_exit=force_exit, stage_timeout=0.5
        )
        assert process.returncode is not None
    finally:
        if process.returncode is None:
            process.kill()
            _ = await process.wait()
    await env.settle_publications(agent)
    assert env.read_publications_via_prod_reader(agent, UserDeliveryMode.NAIVE) == [
        (0, _recorded_reply(_CLAUDE)),
    ]


async def test_switch_commit_is_atomic_when_host_crashes_after_staging(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=_CLAUDE, mode=UserDeliveryMode.NAIVE)
    owner = await _admit(env, agent)
    final_write = await _stage_recording(env, owner, _CLAUDE)
    with pytest.raises(SimulatedHostCrashError):
        _ = await _switch(env, owner, _AGY, final_write=final_write, crash_in_transaction=True)
    with db_conn.transaction():
        assert db_conn.execute(
            "SELECT s.epoch,a.harness FROM agent_runtime_streams s "
            "JOIN agents_meta a ON a.id=s.agent_id WHERE s.agent_id=%s",
            (agent,),
        ).fetchone() == (0, _CLAUDE.value)
        assert db_conn.execute(
            "SELECT epoch,state FROM runtime_record_bindings WHERE agent_id=%s ORDER BY epoch",
            (agent,),
        ).fetchall() == [(0, "active")]
        assert db_conn.execute(
            "SELECT status FROM inbound_messages WHERE agent_id=%s AND kind='restart'",
            (agent,),
        ).fetchone() == ("claimed",)
    _ = await _switch(env, owner, _AGY, enqueue=False)
    with db_conn.transaction():
        closed = db_conn.execute(
            "DELETE FROM agent_runtime_events WHERE agent_id=%s AND epoch=0 "
            "AND kind='turn_ended' RETURNING turn_id",
            (agent,),
        )
        assert closed.fetchone() is not None
    async with aops_pool.connection() as conn:
        assert await dangling_turns(conn, agent_id=agent, include_running=True) == []
    await env.settle_publications(agent)
    assert env.read_publications_via_prod_reader(agent, UserDeliveryMode.NAIVE) == [
        (0, _recorded_reply(_CLAUDE)),
    ]


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE runtime_record_bindings SET revision=revision+1 WHERE agent_id=%s AND epoch=0",
        "UPDATE runtime_source_watermarks w SET anchor_digest=repeat('a',64) "
        "FROM runtime_record_bindings b WHERE b.binding_id=w.binding_id "
        "AND b.agent_id=%s AND b.epoch=0 AND w.source_kind='record'",
        "UPDATE runtime_source_watermarks w SET observation='revised concurrently' "
        "FROM runtime_record_bindings b WHERE b.binding_id=w.binding_id "
        "AND b.agent_id=%s AND b.epoch=0 AND w.source_kind='timing'",
    ],
    ids=["revision", "digest", "sidecar"],
)
async def test_switch_detects_source_changes_after_sampling(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    change: LiteralString,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=_AGY, mode=UserDeliveryMode.NAIVE)
    owner = await _admit(env, agent)
    final_write = await _stage_recording(env, owner, _AGY)

    def change_after_sample() -> None:
        with db_conn.transaction():
            assert db_conn.execute(change, (agent,)).rowcount == 1

    _ = await _switch(
        env, owner, _CLAUDE, final_write=final_write, after_sample=change_after_sample
    )
    with db_conn.transaction():
        assert db_conn.execute(
            "SELECT kind FROM agent_runtime_events WHERE agent_id=%s AND epoch=1 ORDER BY seq",
            (agent,),
        ).fetchall() == [("harness_switch",), ("history_gap",)]


async def test_switch_commits_if_draining_the_old_tail_times_out(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    loguru_records: LogRecords,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=_CLAUDE, mode=UserDeliveryMode.NAIVE)
    owner = await _admit(env, agent)
    final_write = await _stage_recording(env, owner, _CLAUDE)
    writer = env.recovery.switch_writer
    original = writer._settle_sampled_tail

    async def stalled_drain(*_args: object) -> None:
        await asyncio.Event().wait()

    writer._settle_sampled_tail = AsyncMock(side_effect=stalled_drain)
    try:
        async with asyncio.timeout(3):
            _ = await _switch(env, owner, _AGY, final_write=final_write, stage_timeout=0.1)
    finally:
        writer._settle_sampled_tail = original
    [gap] = loguru_records.extras(level="WARNING", event="runtime_harness_switch_gap")
    assert gap["reasons"] == (
        "old tail did not settle: TimeoutError",
        "departing range closed before the observed record end",
    )


async def test_codex_to_native_preserves_the_recorded_reply_without_allocating_a_binding(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.CODEX, mode=UserDeliveryMode.NAIVE)
    owner = await _admit(env, agent)
    final_write = await _stage_recording(env, owner, Harness.CODEX)
    _ = await _switch(env, owner, Harness.MEIVA, final_write=final_write)
    await env.settle_publications(agent)
    bridge = _RECORDINGS / Harness.CODEX.value / "bridge.jsonl"
    frames = [loads(line) for line in bridge.read_text().splitlines()]
    expected = [(0, frame["event"]["text"]) for frame in frames if frame["kind"] == "AssistantText"]
    assert env.read_publications_via_prod_reader(agent, UserDeliveryMode.NAIVE) == expected
    with db_conn.transaction():
        assert db_conn.execute(
            "SELECT epoch FROM agent_runtime_streams WHERE agent_id=%s", (agent,)
        ).fetchone() == (1,)
        assert db_conn.execute(
            "SELECT epoch,state FROM runtime_record_bindings WHERE agent_id=%s", (agent,)
        ).fetchall() == [(0, "sealed")]


async def test_target_registry_timeout_resumes_an_existing_generation_at_eof(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.MEIVA, mode=UserDeliveryMode.NAIVE)
    source = _RECORDINGS / _CLAUDE.value
    session = loads((source / "bridge.jsonl").read_text().splitlines()[-1])["event"]["session_id"]
    record = claude_path(env.home, env.workspace, session)
    record.parent.mkdir(parents=True)
    start = record.write_bytes((source / "record.jsonl").read_bytes())
    stamp = "2026-12-03T00:00:00+00:00"
    env.registry.save(
        SessionRecord(
            agent, session, str(env.workspace), "test-model", stamp, stamp, _CLAUDE.value, 3
        )
    )
    owner = await _admit(env, agent)
    launches = env.recovery._launches
    resolve = launches.resolve_switch_session

    async def stalled_lookup(*_args: object) -> None:
        await asyncio.Event().wait()

    launches.resolve_switch_session = AsyncMock(side_effect=stalled_lookup)
    try:
        async with asyncio.timeout(3):
            _ = await _switch(env, owner, _CLAUDE, stage_timeout=0.1)
    finally:
        launches.resolve_switch_session = resolve
    owner = await _admit(env, agent)
    assert await env.recovery.before_turn(owner, _CLAUDE)
    with db_conn.transaction():
        assert db_conn.execute(
            "SELECT b.session_id,b.process_generation,b.state,w.epoch_start "
            "FROM runtime_record_bindings b JOIN runtime_source_watermarks w USING (binding_id) "
            "WHERE b.agent_id=%s AND b.epoch=1 AND w.source_kind='record'",
            (agent,),
        ).fetchone() == (session, 3, "active", start)
        assert db_conn.execute(
            "SELECT kind FROM agent_runtime_events WHERE agent_id=%s ORDER BY seq",
            (agent,),
        ).fetchall() == [("harness_switch",), ("history_gap",)]


@pytest.mark.parametrize("created_epoch", [None, 0, 1])
@pytest.mark.parametrize("offset_ms", [-800, 800])
async def test_late_file_uses_epoch_creation_to_choose_its_start(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    created_epoch: int | None,
    offset_ms: int,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=Harness.MEIVA, mode=UserDeliveryMode.NAIVE)
    source = _RECORDINGS / _CLAUDE.value
    frames = [loads(line) for line in (source / "bridge.jsonl").read_text().splitlines()]
    session = frames[-1]["event"]["session_id"]
    record = claude_path(env.home, env.workspace, session)
    record.parent.mkdir(parents=True)

    def register_session(stamp: str) -> None:
        env.registry.save(
            SessionRecord(
                agent,
                session,
                str(env.workspace),
                "test-model",
                stamp,
                stamp,
                _CLAUDE.value,
                1,
            )
        )

    existing_session = created_epoch != 1
    if existing_session:
        register_session("2026-12-03T00:00:00+00:00")
    if created_epoch == 0:
        with db_conn.transaction():
            _ = db_conn.execute(
                "INSERT INTO runtime_harness_session_facts"
                "(agent_id,harness,session_id,created_epoch) VALUES (%s,%s,%s,0)",
                (agent, _CLAUDE.value, session),
            )
    _ = await _switch(env, await _admit(env, agent), _CLAUDE)
    epoch = db_conn.execute(
        "SELECT session_id,source_start,started_at FROM agent_harness_epochs WHERE agent_id=%s AND seq=1",
        (agent,),
    ).fetchone()
    assert epoch is not None and epoch[:2] == (None, None)
    db_conn.commit()
    register_session((epoch[2] + timedelta(milliseconds=offset_ms)).isoformat())
    owner = await _admit(env, agent)
    if not existing_session:
        await record_session_creation(aops_pool, owner, session)
    turn = TurnStarted(**frames[0]["event"])
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO inbound_messages(agent_id,content,kind,source,status,claimed_at,payload) "
            "VALUES(%s,'Recorded timeline request','chat','user','claimed',now(),%s)",
            (agent, Jsonb({INPUT_KEY_FIELD: turn.keys[0]})),
        )
    observer = ExternalDrafts(
        aops_pool,
        owner,
        UserDeliveryMode.NAIVE,
        lambda _: None,
        None,
        clock=system_clock(),
    )
    await observer.observe(turn, session)
    size = record.write_bytes((source / "record.jsonl").read_bytes())
    await env.recovery.recover(owner)
    await env.settle_publications(agent)
    expected = [] if existing_session else [(1, _recorded_reply(_CLAUDE))]
    assert env.read_publications_via_prod_reader(agent, UserDeliveryMode.NAIVE) == expected
    with db_conn.transaction():
        assert db_conn.execute(
            "SELECT w.epoch_start FROM runtime_source_watermarks w "
            "JOIN runtime_record_bindings b USING (binding_id) "
            "WHERE b.agent_id=%s AND b.epoch=1 AND w.source_kind='record'",
            (agent,),
        ).fetchone() == (size if existing_session else 0,)
        assert db_conn.execute(
            "SELECT count(*) FROM agent_runtime_events WHERE agent_id=%s AND kind='history_gap'",
            (agent,),
        ).fetchone() == (int(existing_session),)


async def test_previous_turn_end_survives_two_transient_failures(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=_CLAUDE, mode=UserDeliveryMode.NAIVE)
    owner = await _admit(env, agent)
    frame = loads((_RECORDINGS / _CLAUDE.value / "bridge.jsonl").read_text().splitlines()[0])
    opening = TurnStarted(**frame["event"])
    with db_conn.transaction():
        _ = db_conn.execute("CREATE SEQUENCE runtime_end_retries")
        _ = db_conn.execute(
            """
            CREATE FUNCTION fail_first_turn_ends() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.kind='turn_ended' AND nextval('runtime_end_retries') <= 2 THEN
                    RAISE EXCEPTION 'transient close failure' USING ERRCODE='40001';
                END IF;
                RETURN NEW;
            END
            $$
            """
        )
        _ = db_conn.execute(
            "CREATE TRIGGER fail_first_turn_ends BEFORE INSERT ON agent_runtime_events "
            "FOR EACH ROW EXECUTE FUNCTION fail_first_turn_ends()"
        )
    observer = ExternalDrafts(
        aops_pool,
        owner,
        UserDeliveryMode.NAIVE,
        lambda _: None,
        None,
        clock=system_clock(),
        pending_ends=env.recovery.pending_ends,
    )
    await observer.observe(opening, env.claude_session)
    await observer.observe(
        completed_event(opening.turn_id, env.claude_session, 1), env.claude_session
    )
    await observer.observe(
        replace(opening, turn_id="second-turn", keys=("second-input",)), env.claude_session
    )
    await observer.finish(force=True)
    with db_conn.transaction():
        assert db_conn.execute(
            "SELECT count(*) FROM agent_runtime_events o WHERE o.agent_id=%s AND o.kind='turn_opened' "
            "AND NOT EXISTS (SELECT 1 FROM agent_runtime_events e WHERE e.agent_id=o.agent_id "
            "AND e.turn_id=o.turn_id AND e.kind='turn_ended')",
            (agent,),
        ).fetchone() == (0,)
        assert db_conn.execute(
            "SELECT kind FROM agent_runtime_events WHERE agent_id=%s ORDER BY seq", (agent,)
        ).fetchall() == [("turn_opened",), ("turn_ended",), ("turn_opened",), ("turn_ended",)]


async def test_reserve_failure_and_usage_failure_do_not_prevent_live_delivery(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=_CLAUDE, mode=UserDeliveryMode.NAIVE)
    owner = await _admit(env, agent)
    launches = env.recovery._launches
    reserve = launches.reserve
    launches.reserve = AsyncMock(side_effect=StaleSourceError("first reserve failed"))
    try:
        assert await env.recovery.before_turn(owner, _CLAUDE)
    finally:
        launches.reserve = reserve
    assert db_conn.execute(
        "SELECT count(*) FROM runtime_record_bindings WHERE agent_id=%s", (agent,)
    ).fetchone() == (0,)
    db_conn.commit()
    session, turn, frames = _write_record_after_reserve_failure(env, agent)
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO inbound_messages(agent_id,content,kind,source,status,claimed_at,payload) "
            "VALUES(%s,'Recorded timeline request','chat','user','claimed',now(),%s)",
            (agent, Jsonb({INPUT_KEY_FIELD: turn.keys[0]})),
        )
        _ = db_conn.execute("CREATE SEQUENCE usage_witness_failures")
        _ = db_conn.execute(
            """
            CREATE FUNCTION fail_usage_witness() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.fact_key LIKE 'usage:%' THEN
                    PERFORM nextval('usage_witness_failures');
                    RAISE EXCEPTION 'usage unavailable';
                END IF;
                RETURN NEW;
            END
            $$
            """
        )
        _ = db_conn.execute(
            "CREATE TRIGGER fail_usage_witness BEFORE INSERT ON runtime_source_facts "
            "FOR EACH ROW EXECUTE FUNCTION fail_usage_witness()"
        )
    try:
        observer = ExternalDrafts(
            aops_pool,
            owner,
            UserDeliveryMode.NAIVE,
            lambda _: None,
            None,
            clock=system_clock(),
            ingest=partial(env.recovery.persist_live, owner),
        )
        _ = await observer.observe(turn, session)
        for frame in frames:
            if frame["kind"] == "TextDelta":
                _ = await observer.observe(TextDelta(**frame["event"]), session)
            if frame["kind"] == "TextBlockCompleted" and frame["event"]["kind"] == "reply":
                _ = await observer.observe(TextBlockCompleted(**frame["event"]), session)
        _ = await observer.flush_completed()
        await env.settle_publications(agent)
        assert env.read_publications_via_prod_reader(agent, UserDeliveryMode.NAIVE) == [
            (0, _recorded_reply(_CLAUDE)),
        ]
        assert db_conn.execute("SELECT is_called FROM usage_witness_failures").fetchone() == (True,)
    finally:
        db_conn.rollback()
        with db_conn.transaction():
            _ = db_conn.execute("DROP TRIGGER fail_usage_witness ON runtime_source_facts")
            _ = db_conn.execute("DROP FUNCTION fail_usage_witness()")
            _ = db_conn.execute("DROP SEQUENCE usage_witness_failures")


def _write_record_after_reserve_failure(env: SwitchEnv, agent: int):
    source = _RECORDINGS / _CLAUDE.value
    frames = [loads(line) for line in (source / "bridge.jsonl").read_text().splitlines()]
    turn = TurnStarted(**frames[0]["event"])
    session = frames[-1]["event"]["session_id"]
    record = claude_path(env.home, env.workspace, session)
    record.parent.mkdir(parents=True)
    stamp = datetime.now(UTC).isoformat()
    env.registry.save(
        SessionRecord(
            agent, session, str(env.workspace), "test-model", stamp, stamp, _CLAUDE.value, 1
        )
    )
    _ = record.write_bytes((source / "record.jsonl").read_bytes())
    return session, turn, frames
