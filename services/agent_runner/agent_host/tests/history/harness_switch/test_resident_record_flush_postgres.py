from pathlib import Path
from unittest.mock import AsyncMock

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime, settle_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from base.api_contracts.agent_contract import Harness
from base.db import Database
from base.events.live.bus import EventBus
from base.lm.harness.registry import SessionRecord
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.scheduling.record_recovery.host_recovery import (
    ResidentSession,
)
from services.agent_runner.agent_host.tests.history.harness_switch.switch_recovery_support import (
    MACHINE,
    SwitchEnv,
    agy_path,
    append_agy_turn,
    create_stream_agent,
    insert_claimed_chat,
)


async def _assert_saved_attachment(
    env: SwitchEnv, incarnation: RuntimeIncarnation, harness: Harness, record: SessionRecord
) -> None:
    launches = env.recovery._launches
    assert await launches.attached_to(
        incarnation, MACHINE, harness, record.session_id, record.generation
    )
    assert not await launches.attached_to(
        incarnation, MACHINE, harness, record.session_id, record.generation + 1
    )
    with env.db_conn.transaction():
        _ = env.db_conn.execute(
            "UPDATE runtime_record_bindings SET state='launch_pending' WHERE agent_id=%s",
            (incarnation.agent_id,),
        )
    assert not await launches.attached_to(
        incarnation, MACHINE, harness, record.session_id, record.generation
    )
    with env.db_conn.transaction():
        _ = env.db_conn.execute(
            "UPDATE runtime_record_bindings SET state='active' WHERE agent_id=%s",
            (incarnation.agent_id,),
        )


@pytest.mark.parametrize("entry", ["before_turn", "live", "stale_live"])
async def test_attached_resident_still_recovers_new_record_rows(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    entry: str,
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

    await _assert_saved_attachment(env, incarnation, harness, record)

    key = insert_claimed_chat(db_conn, agent, "A new recorded input")
    append_agy_turn(
        agy_path(env.home, record.session_id),
        input_key=key,
        input_text="A new recorded input",
        reply_text="MEIVA_DISPLAY_TO_USER\nSecond",
    )

    resident = ResidentSession(
        record.session_id, record.generation + (1 if entry == "stale_live" else 0)
    )
    launches = env.recovery._launches
    original_attach, original_ensure = launches.attach, launches.ensure_current
    attach, ensure = AsyncMock(wraps=original_attach), AsyncMock(wraps=original_ensure)
    launches.attach, launches.ensure_current = attach, ensure
    try:
        if entry == "before_turn":
            assert await env.recovery.before_turn(incarnation, harness, resident=resident)
        else:
            assert await env.recovery.persist_live(
                incarnation, lambda _: None, resident=lambda: resident
            )
            assert await env.recovery.persist_live(
                incarnation, lambda _: None, resident=lambda: resident
            )
        if entry == "stale_live":
            assert attach.await_count == ensure.await_count == 2
        else:
            attach.assert_not_awaited()
            ensure.assert_not_awaited()
    finally:
        launches.attach, launches.ensure_current = original_attach, original_ensure
    assert await settle_hosted_runtime(aops_pool, incarnation, bus=event_bus)
    await env.settle_publications(agent)
    assert env.read_publications_via_prod_reader(agent) == [(0, "First"), (0, "Second")]
