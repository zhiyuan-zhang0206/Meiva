import asyncio
from pathlib import Path
from typing import LiteralString

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import settle_hosted_runtime
from base.agents.epochs.session_facts import session_is_blocked
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db import Database
from base.events.live.bus import EventBus
from base.log.tests.log_records import LogRecords
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.tests.history.harness_switch.switch_recovery_support import (
    SwitchEnv,
    create_stream_agent,
)
from services.agent_runner.agent_host.tests.history.harness_switch.test_hosted_record_switch_postgres import (
    admit,
    recorded_reply,
    stage_recording,
    switch_runtime,
)

_CLAUDE = Harness.CLAUDE_CODE
_AGY = Harness.ANTIGRAVITY


@pytest.mark.parametrize("exit_timeout", [False, True])
async def test_switch_before_the_session_facts_expansion(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    exit_timeout: bool,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=_CLAUDE, mode=UserDeliveryMode.NAIVE)
    owner = await admit(env, agent)
    with db_conn.transaction():
        _ = db_conn.execute(
            "ALTER TABLE runtime_harness_session_facts RENAME TO hidden_session_facts"
        )
    try:
        path, data = await stage_recording(env, owner, _CLAUDE)
        _ = path.write_bytes(data)
        session = env.registry.load(agent, harness=_CLAUDE.value)
        assert session is not None
        assert not await session_is_blocked(aops_pool, agent, _CLAUDE.value, session.session_id)
        command = await switch_runtime(
            env, owner, _AGY, exit_timeout=exit_timeout, succeeds=not exit_timeout
        )
        if exit_timeout:
            await _assert_failed_switch(env, owner, command, "session facts table is unavailable")
        else:
            with db_conn.transaction():
                assert db_conn.execute(
                    "SELECT seq FROM agent_harness_epochs WHERE agent_id=%s AND ended_at IS NULL",
                    (agent,),
                ).fetchone() == (1,)
    finally:
        db_conn.rollback()
        with db_conn.transaction():
            _ = db_conn.execute(
                "ALTER TABLE hidden_session_facts RENAME TO runtime_harness_session_facts"
            )


async def _assert_failed_switch(
    env: SwitchEnv, owner: RuntimeIncarnation, command: int, detail: str
) -> None:
    with env.db_conn.transaction():
        receipt = env.db_conn.execute(
            "SELECT status,payload->'lifecycle_receipt'->>'outcome', "
            "payload->'lifecycle_receipt'->>'failure_reason' FROM inbound_messages WHERE id=%s",
            (command,),
        ).fetchone()
        assert receipt is not None and receipt[:2] == ("done", "failed")
        assert detail in receipt[2]
        assert env.db_conn.execute(
            "SELECT e.seq,e.harness FROM agent_harness_epochs e "
            "JOIN agents_meta a ON a.id=e.agent_id AND a.harness=e.harness "
            "WHERE e.agent_id=%s AND e.ended_at IS NULL",
            (owner.agent_id,),
        ).fetchone() == (0, _CLAUDE.value)
    assert await settle_hosted_runtime(env.aops_pool, owner, bus=env.event_bus)
    next_owner = await admit(env, owner.agent_id)
    assert next_owner.write_lease is not None and next_owner.write_lease.harness == _CLAUDE.value
    assert await env.recovery.before_turn(next_owner, _CLAUDE)


@pytest.mark.parametrize(
    ("guard_before_retirement", "lock_owner_row"),
    [(False, False), (True, False), (True, True)],
)
async def test_resume_fence_lock_timeout_finishes_the_command_and_keeps_the_old_harness(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    loguru_records: LogRecords,
    guard_before_retirement: bool,
    lock_owner_row: bool,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=_CLAUDE, mode=UserDeliveryMode.NAIVE)
    owner = await admit(env, agent)
    _ = await stage_recording(env, owner, _CLAUDE)
    retired: list[int] = []
    async with await psycopg.AsyncConnection.connect(db_conn.info.dsn) as blocker:

        async def take_lock() -> None:
            query: LiteralString = (
                "SELECT 1 FROM agents_meta WHERE id=%s FOR UPDATE"
                if lock_owner_row
                else "SELECT 1 FROM runtime_harness_session_facts WHERE agent_id=%s FOR UPDATE"
            )
            _ = await blocker.execute(query, (agent,))

        async with asyncio.timeout(2):
            command = await switch_runtime(
                env,
                owner,
                _AGY,
                exit_timeout=True,
                stage_timeout=0.15,
                succeeds=False,
                retire=retired.append if guard_before_retirement else None,
                before_sample=take_lock,
            )
        [failure] = loguru_records.extras(level="WARNING", event="runtime_harness_switch_failed")
        assert (failure["agent_id"], failure["command_id"]) == (agent, command)
        assert "lock deadline" in str(failure["reason"])
    assert retired == []
    await _assert_failed_switch(env, owner, command, "lock deadline")


async def test_clean_retirement_releases_the_installed_guard_and_preserves_legacy_session(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=_CLAUDE, mode=UserDeliveryMode.NAIVE)
    owner = await admit(env, agent)
    path, data = await stage_recording(env, owner, _CLAUDE)
    session = env.registry.load(agent, harness=_CLAUDE.value)
    assert session is not None
    with db_conn.transaction():
        _ = db_conn.execute("DELETE FROM runtime_harness_session_facts WHERE agent_id=%s", (agent,))

    def retire(_agent: int) -> None:
        with db_conn.transaction():
            assert db_conn.execute(
                "SELECT blocked_epoch,released_at FROM runtime_harness_session_facts WHERE agent_id=%s",
                (agent,),
            ).fetchone() == (0, None)

    _ = await switch_runtime(env, owner, _AGY, retire=retire, final_write=(path, data))
    assert not await session_is_blocked(aops_pool, agent, _CLAUDE.value, session.session_id)
    with db_conn.transaction():
        assert db_conn.execute(
            "SELECT created_epoch,blocked_epoch,released_at IS NOT NULL "
            "FROM runtime_harness_session_facts WHERE agent_id=%s",
            (agent,),
        ).fetchone() == (None, 0, True)
    await env.settle_publications(agent)
    assert env.read_publications_via_prod_reader(agent, UserDeliveryMode.NAIVE) == [
        (0, recorded_reply(_CLAUDE))
    ]


@pytest.mark.parametrize("force_needed", [False, True])
async def test_final_switch_lock_timeout_finishes_the_command_while_owner_is_locked(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    loguru_records: LogRecords,
    force_needed: bool,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=_CLAUDE, mode=UserDeliveryMode.NAIVE)
    owner = await admit(env, agent)
    path, data = await stage_recording(env, owner, _CLAUDE)
    retired: list[int] = []
    abandoned: list[int] = []

    async def confirm_forced_exit(agent_id: int) -> bool:
        assert agent_id == agent
        return True

    with psycopg.connect(db_conn.info.dsn) as blocker:

        def take_lock_after_preparation() -> None:
            _ = blocker.execute("SELECT 1 FROM agents_meta WHERE id=%s FOR UPDATE", (agent,))

        async with asyncio.timeout(2):
            command = await switch_runtime(
                env,
                owner,
                _AGY,
                final_write=(path, data),
                exit_timeout=force_needed,
                force_exit=confirm_forced_exit if force_needed else None,
                abandon=abandoned.append,
                retire=retired.append,
                succeeds=False,
                stage_timeout=0.15,
                after_sample=take_lock_after_preparation,
            )
        assert blocker.execute(
            "SELECT status,payload->'lifecycle_receipt'->>'outcome' "
            "FROM inbound_messages WHERE id=%s",
            (command,),
        ).fetchone() == ("done", "failed")
    assert retired == [agent]
    assert abandoned == ([agent] if force_needed else [])
    [failure] = loguru_records.extras(level="WARNING", event="runtime_harness_switch_failed")
    assert (failure["agent_id"], failure["command_id"]) == (agent, command)
    await _assert_failed_switch(env, owner, command, "final harness switch transaction")
