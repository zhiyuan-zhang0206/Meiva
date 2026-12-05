import asyncio
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.boot_recovery import recover_interrupted_turns_at_start
from agent.ownership.hosted import (
    AdmissionRefusal,
    admit_hosted_runtime,
    explain_admission_refusal,
    settle_hosted_runtime,
    stamp_turn_fatal,
)
from agent.ownership.tests.ownership_support import BusTap, insert
from base.db import Database, create_agent
from base.events.live.bus import EventBus
from base.native_process.runtime_incarnation import RuntimeIncarnation


def _agent(conn: psycopg.Connection, *, pending: bool = True) -> int:
    agent_id = create_agent(conn)
    conn.execute(
        "INSERT INTO agents_meta (id, status, machine) VALUES (%s, 'idling', 'host-test') "
        "ON CONFLICT (id) DO UPDATE SET status = 'idling', machine = 'host-test'",
        (agent_id,),
    )
    conn.commit()
    if pending:
        insert(conn, agent_id)
    return agent_id


async def test_settlement_publishes_the_agent_updated_hint(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    bus_tap: BusTap,
) -> None:
    agent_id = _agent(db_conn)
    incarnation = await admit_hosted_runtime(aops_pool, agent_id, "host-test", uuid4(), db=database)
    assert incarnation is not None
    assert await bus_tap.agent_updated_ids() == []

    assert await settle_hosted_runtime(aops_pool, incarnation, bus=event_bus)

    assert await bus_tap.agent_updated_ids() == [agent_id]


async def test_resident_can_keep_lease_while_reborrowing_foreground_slot(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
) -> None:
    agent_id, owner = _agent(db_conn), uuid4()
    first = await admit_hosted_runtime(aops_pool, agent_id, "host-test", owner, db=database)
    assert first is not None
    assert await settle_hosted_runtime(
        aops_pool,
        first,
        bus=event_bus,
    )
    second = await admit_hosted_runtime(
        aops_pool, agent_id, "host-test", owner, db=database, resident=first
    )
    assert second == first


@pytest.mark.parametrize("status", ["running", "idling"])
async def test_another_owner_takes_over_and_fences_the_old_settlement(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    status: str,
    database: Database,
    event_bus: EventBus,
) -> None:
    agent_id = _agent(db_conn)
    old = await admit_hosted_runtime(aops_pool, agent_id, "host-test", uuid4(), db=database)
    assert old is not None
    if status == "idling":
        assert await settle_hosted_runtime(aops_pool, old, bus=event_bus)
    new = await admit_hosted_runtime(aops_pool, agent_id, "host-test", uuid4(), db=database)
    assert new is not None and new.generation != old.generation
    assert not await settle_hosted_runtime(aops_pool, old, bus=event_bus)


async def test_admission_and_settlement_record_the_status_they_moved_from_and_to(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
) -> None:
    agent_id = _agent(db_conn)
    assert await admit_hosted_runtime(aops_pool, agent_id, "host-test", uuid4(), db=database)
    takeover = await admit_hosted_runtime(aops_pool, agent_id, "host-test", uuid4(), db=database)
    assert takeover is not None
    assert await settle_hosted_runtime(aops_pool, takeover, bus=event_bus)

    assert db_conn.execute(
        "SELECT attributes->>'from', attributes->>'to' FROM audit_events "
        "WHERE agent_id = %s AND event_name = 'status_change' ORDER BY id",
        (agent_id,),
    ).fetchall() == [("idling", "running"), ("running", "running"), ("running", "idling")]


async def test_admission_accepts_hidden_idling_and_refuses_other_machine_rows(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> None:
    hidden, elsewhere = _agent(db_conn), _agent(db_conn)
    db_conn.execute("UPDATE agents_meta SET display_to_user=FALSE WHERE id=%s", (hidden,))
    db_conn.execute("UPDATE agents_meta SET machine='other-host' WHERE id=%s", (elsewhere,))
    db_conn.commit()
    admitted = await admit_hosted_runtime(aops_pool, hidden, "host-test", uuid4(), db=database)
    assert admitted is not None
    assert db_conn.execute("SELECT status FROM agents_meta WHERE id=%s", (hidden,)).fetchone() == (
        "running",
    )
    assert (
        await admit_hosted_runtime(aops_pool, elsewhere, "host-test", uuid4(), db=database) is None
    )
    assert db_conn.execute(
        "SELECT status, machine, runtime_owner FROM agents_meta WHERE id=%s", (elsewhere,)
    ).fetchone() == ("idling", "other-host", None)


async def test_admission_activates_missing_stream_once(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, database: Database
) -> None:
    agent_id, owner, attempt = _agent(db_conn), uuid4(), uuid4()
    assert (
        db_conn.execute(
            "SELECT 1 FROM agent_runtime_streams WHERE agent_id=%s", (agent_id,)
        ).fetchone()
        is None
    )
    first = await admit_hosted_runtime(
        aops_pool, agent_id, "host-test", owner, db=database, admission_attempt_id=attempt
    )
    assert first is not None and first.write_lease is not None
    stream_query = (
        "SELECT active, epoch, context_id, native_history_checkpoint_id "
        "FROM agent_runtime_streams WHERE agent_id=%s"
    )
    saved = db_conn.execute(stream_query, (agent_id,)).fetchone()
    assert saved is not None and saved[:2] == (True, first.write_lease.epoch)
    assert saved[3] is None
    retry = await admit_hosted_runtime(
        aops_pool, agent_id, "host-test", owner, db=database, admission_attempt_id=attempt
    )
    assert retry == first
    assert db_conn.execute(stream_query, (agent_id,)).fetchone() == saved


