import asyncio
import json
import os
import signal
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import settle_running_rows_at_start
from base.agents.runtime_events.boundaries import dangling_turns, turn_event
from base.agents.runtime_events.model import SealBatch, UntimedRecoveredEvent
from base.agents.runtime_events.store import append_runtime_batch_locked
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.db import create_agent


def _agent_on(conn: psycopg.Connection[Any], *, machine_name: str) -> int:
    agent_id = create_agent(conn)
    conn.execute(
        "INSERT INTO agents_meta(id,status,machine) VALUES(%s,'idling',%s)",
        (agent_id, machine_name),
    )
    conn.commit()
    return agent_id


async def test_boot_settles_only_this_machines_running_rows(
    db_conn: psycopg.Connection[Any],
    aops_pool: AsyncConnectionPool[Any],
    machine_identity: MachineIdentityReader,
) -> None:
    local = machine_identity.name()
    running_here = _agent_on(db_conn, machine_name=local)
    running_elsewhere = _agent_on(db_conn, machine_name="another-machine")
    idling_here = _agent_on(db_conn, machine_name=local)
    terminated_here = _agent_on(db_conn, machine_name=local)
    db_conn.execute(
        "UPDATE agents_meta SET status='running' WHERE id IN (%s,%s)",
        (running_here, running_elsewhere),
    )
    db_conn.execute("UPDATE agents_meta SET status='terminated' WHERE id=%s", (terminated_here,))
    db_conn.commit()

    assert await settle_running_rows_at_start(aops_pool, local) == [running_here]

    rows = db_conn.execute(
        "SELECT id,status FROM agents_meta WHERE id IN (%s,%s,%s,%s) ORDER BY id",
        (running_here, running_elsewhere, idling_here, terminated_here),
    ).fetchall()
    db_conn.commit()
    assert dict(rows) == {
        running_here: "idling",
        running_elsewhere: "running",
        idling_here: "idling",
        terminated_here: "terminated",
    }


async def _child_commit_and_kill() -> None:
    dsn, agent, wire = json.load(sys.stdin)
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        assert await append_runtime_batch_locked(conn, agent, SealBatch.model_validate_json(wire))
    os.kill(os.getpid(), signal.SIGKILL)


async def _leave_running_writer_after_kill(dsn: str, agent: int, batch: SealBatch) -> None:
    payload = json.dumps((dsn, agent, batch.model_dump_json())).encode()
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        str(Path(__file__).resolve()),
        stdin=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(10):
            _, stderr = await child.communicate(payload)
    finally:
        if child.returncode is None:
            child.kill()
            _ = await child.wait()
    assert child.returncode == -signal.SIGKILL, stderr.decode(errors="replace")


@pytest.mark.parametrize("timed", [True, False])
async def test_host_restart_closes_the_abandoned_current_turn_in_the_settlement_transaction(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, timed: bool
) -> None:
    machine = "crashed-host"
    agent = _agent_on(db_conn, machine_name=machine)
    context, turn = uuid4(), uuid4()
    at = datetime(2026, 12, 4, 14, 20, tzinfo=UTC)
    latest = at + timedelta(seconds=3) if timed else None
    with db_conn.transaction():
        _ = db_conn.execute("UPDATE agents_meta SET status='running' WHERE id=%s", (agent,))
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) "
            "VALUES(%s,0,'meiva','birth')",
            (agent,),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) "
            "VALUES(%s,0,%s,true)",
            (agent, context),
        )
    opened = turn_event(agent, 0, context, turn, boundary="opened", at=at)
    event = (
        opened.model_copy(update={"ended_at": latest})
        if timed
        else UntimedRecoveredEvent.model_validate(
            opened.model_dump(exclude={"started_at", "ended_at"})
        )
    )
    await _leave_running_writer_after_kill(
        db_conn.info.dsn, agent, SealBatch(epoch=0, context_id=context, events=(event,))
    )
    async with aops_pool.connection() as conn:
        assert len(await dangling_turns(conn, agent_id=agent, include_running=True)) == 1

    if timed:
        with db_conn.transaction():
            _ = db_conn.execute(
                "ALTER TABLE agent_runtime_events ADD CONSTRAINT reject_repaired_boundary "
                "CHECK (kind <> 'turn_ended') NOT VALID"
            )
        try:
            with pytest.raises(psycopg.errors.CheckViolation, match="reject_repaired_boundary"):
                _ = await settle_running_rows_at_start(aops_pool, machine)
            with db_conn.transaction():
                assert db_conn.execute(
                    "SELECT status FROM agents_meta WHERE id=%s", (agent,)
                ).fetchone() == ("running",)
        finally:
            with db_conn.transaction():
                _ = db_conn.execute(
                    "ALTER TABLE agent_runtime_events DROP CONSTRAINT reject_repaired_boundary"
                )

    assert await settle_running_rows_at_start(aops_pool, machine) == [agent]
    assert await settle_running_rows_at_start(aops_pool, machine) == []
    async with aops_pool.connection() as conn:
        assert await dangling_turns(conn, agent_id=agent) == []
    assert db_conn.execute(
        "SELECT a.status,e.started_at,e.ended_at FROM agents_meta a "
        "JOIN agent_runtime_events e ON a.id=e.agent_id "
        "WHERE a.id=%s AND e.turn_id=%s AND e.kind='turn_ended'",
        (agent, turn),
    ).fetchall() == [("idling", latest, latest)]


if __name__ == "__main__":
    asyncio.run(_child_commit_and_kill())
