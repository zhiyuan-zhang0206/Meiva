from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from functools import partial
from json import loads
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from base.agents.epochs.session_facts import record_session_creation
from base.agents.messages.harness_input_key import INPUT_KEY_FIELD
from base.api_contracts.agent_contract import Harness
from base.api_contracts.usage import (
    ExternalUsageStage,
    ExternalUsageTurn,
    UsageEvidence,
    UsageEvidenceStatus,
)
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock.tests.fakes import system_clock
from base.db import Database
from base.events.live.bus import EventBus
from base.lm.harness import TextBlockCompleted, TextDelta, TurnStarted
from base.lm.harness.registry import SessionRecord
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.runtime_timeline import close_dangling_turn
from services.agent_runner.agent_host.scheduling.record_recovery.store import StaleSourceError
from services.agent_runner.agent_host.scheduling.record_recovery.usage_records import (
    PendingRecordUsage,
)
from services.agent_runner.agent_host.tests.history.harness_switch.switch_recovery_support import (
    SwitchEnv,
    claude_path,
    create_stream_agent,
)
from services.agent_runner.agent_host.tests.history.harness_switch.test_hosted_record_switch_postgres import (
    RECORDINGS,
    admit,
    recorded_reply,
    stage_recording,
)
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts
from services.agent_runner.agent_host.timeline.usage import stage_external_usage

_CLAUDE = Harness.CLAUDE_CODE


@pytest.mark.parametrize("queue_available", [True, False])
async def test_reserve_failure_and_usage_failure_do_not_prevent_live_delivery(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    queue_available: bool,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=_CLAUDE, mode=UserDeliveryMode.NAIVE)
    owner = await admit(env, agent)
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
    session, turn, frames = await _write_record_after_reserve_failure(env, owner)
    usage = ExternalUsageTurn(
        session,
        turn.generation,
        turn.turn_id,
        (UsageEvidence("recorded-usage", "test-model", UsageEvidenceStatus.PENDING),),
        record_key=f"input:{turn.keys[0]}",
    )
    assert await stage_external_usage(aops_pool, owner, usage) == ExternalUsageStage.STAGED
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
                IF NEW.fact_key LIKE 'usage:%' AND nextval('usage_witness_failures') = 1 THEN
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
    if not queue_available:
        with db_conn.transaction():
            _ = db_conn.execute(
                "ALTER TABLE runtime_record_usage_pending RENAME TO hidden_usage_pending"
            )
    try:
        await _publish_recorded_reply(env, owner, session, turn, frames)
        assert env.read_publications_via_prod_reader(agent, UserDeliveryMode.NAIVE) == [
            (0, recorded_reply(_CLAUDE)),
        ]
        assert db_conn.execute(
            "SELECT seal_id FROM agent_runtime_usage_receipts WHERE agent_id=%s", (agent,)
        ).fetchone() == (None,)
        if not queue_available:
            db_conn.commit()
            await env.recovery.recover(owner)
            await env.recovery.recover_once()
            assert db_conn.execute(
                "SELECT count(*) FROM agent_runtime_effects WHERE agent_id=%s AND kind='usage'",
                (agent,),
            ).fetchone() == (0,)
            return
        assert db_conn.execute(
            "SELECT count(*) FROM runtime_record_usage_pending p "
            "JOIN runtime_record_bindings b USING (binding_id) WHERE b.agent_id=%s",
            (agent,),
        ).fetchone() == (1,)
        db_conn.commit()
        await env.recovery.recover(owner)
        assert db_conn.execute(
            "SELECT seal_id IS NOT NULL FROM agent_runtime_usage_receipts WHERE agent_id=%s",
            (agent,),
        ).fetchone() == (True,)
        assert db_conn.execute(
            "SELECT count(*) FROM agent_runtime_effects WHERE agent_id=%s AND kind='usage'",
            (agent,),
        ).fetchone() == (1,)
    finally:
        db_conn.rollback()
        with db_conn.transaction():
            if not queue_available:
                _ = db_conn.execute(
                    "ALTER TABLE hidden_usage_pending RENAME TO runtime_record_usage_pending"
                )
            _ = db_conn.execute("DROP TRIGGER fail_usage_witness ON runtime_source_facts")
            _ = db_conn.execute("DROP FUNCTION fail_usage_witness()")
            _ = db_conn.execute("DROP SEQUENCE usage_witness_failures")


async def _publish_recorded_reply(
    env: SwitchEnv,
    owner: RuntimeIncarnation,
    session: str,
    turn: TurnStarted,
    frames: list[dict[str, Any]],
) -> None:
    observer = ExternalDrafts(
        env.aops_pool,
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
    await env.settle_publications(owner.agent_id)


async def test_slow_usage_transaction_does_not_hold_the_reply_commit(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=_CLAUDE, mode=UserDeliveryMode.NAIVE)
    owner = await admit(env, agent)
    record, raw = await stage_recording(env, owner, _CLAUDE)
    _ = record.write_bytes(raw)
    store = env.recovery._recovery.scanner.store
    seal_usage = store._seal_usage
    entered, release = asyncio.Event(), asyncio.Event()

    async def stall_usage(
        conn: psycopg.AsyncConnection, agent: int, work: PendingRecordUsage
    ) -> None:
        entered.set()
        await release.wait()
        await seal_usage(conn, agent, work)

    store._seal_usage = stall_usage
    recovery = asyncio.create_task(env.recovery.recover(owner))
    try:
        async with asyncio.timeout(5):
            await entered.wait()
        assert db_conn.execute(
            "SELECT kind FROM agent_runtime_events WHERE agent_id=%s AND kind='reply'", (agent,)
        ).fetchone() == ("reply",)
        assert db_conn.execute(
            "SELECT kind FROM agent_runtime_effects WHERE agent_id=%s AND kind='publication'",
            (agent,),
        ).fetchone() == ("publication",)
        async with asyncio.timeout(2):
            assert await close_dangling_turn(aops_pool, owner, UserDeliveryMode.NAIVE) is not None
    finally:
        db_conn.rollback()
        release.set()
        await recovery
        store._seal_usage = seal_usage


async def test_background_recovery_cannot_write_a_running_turn(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = create_stream_agent(db_conn, harness=_CLAUDE, mode=UserDeliveryMode.NAIVE)
    owner = await admit(env, agent)
    assert owner.write_lease is not None
    path, raw = await stage_recording(env, owner, _CLAUDE)
    _ = path.write_bytes(raw)
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE runtime_record_bindings SET next_check_at='-infinity' WHERE agent_id=%s",
            (agent,),
        )
    await env.recovery.recover_once()
    with db_conn.transaction():
        assert db_conn.execute(
            "SELECT runtime_owner,write_lease_id FROM agents_meta WHERE id=%s", (agent,)
        ).fetchone() == (owner.owner, owner.write_lease.id)
        assert db_conn.execute(
            "SELECT count(*) FROM agent_runtime_events WHERE agent_id=%s AND kind='reply'", (agent,)
        ).fetchone() == (0,)


async def _write_record_after_reserve_failure(env: SwitchEnv, owner: RuntimeIncarnation):
    agent = owner.agent_id
    source = RECORDINGS / _CLAUDE.value
    frames = [loads(line) for line in (source / "bridge.jsonl").read_text().splitlines()]
    turn = TurnStarted(**frames[0]["event"])
    session = frames[-1]["event"]["session_id"]
    record = claude_path(env.home, env.workspace, session)
    record.parent.mkdir(parents=True)
    stamp = datetime.now(UTC).isoformat()
    await record_session_creation(env.aops_pool, owner, session)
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
    _ = record.write_bytes((source / "record.jsonl").read_bytes())
    return session, turn, frames
