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

from agent.ownership.boot_recovery import recover_interrupted_turns_at_start
from base.agents.runtime_events.boundaries import dangling_turns, turn_event
from base.agents.runtime_events.model import SealBatch, UntimedRecoveredEvent
from base.agents.runtime_events.store import append_runtime_batch_locked
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.db.tests.identity_rows import create_agent
from services.agent_runner.agent_host.scheduling.pending_wakes import scan_rows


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
    closed_here = _agent_on(db_conn, machine_name=local)
    running_elsewhere = _agent_on(db_conn, machine_name="another-machine")
    idling_here = _agent_on(db_conn, machine_name=local)
    hidden_here = _agent_on(db_conn, machine_name=local)
    db_conn.execute(
        "UPDATE agents_meta SET status='running', last_admission_at=now() WHERE id IN (%s,%s,%s)",
        (running_here, closed_here, running_elsewhere),
    )
    db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,kind,source,content,payload,status,claimed_at) "
        "VALUES (%s,'system_note','system:restart','earlier',"
        '\'{"note_tag":"lifecycle_restart","passive":true}\',\'pending\',NULL), '
        "(%s,'terminate','user','stop',NULL,'done',now())",
        (running_here, closed_here),
    )
    db_conn.execute("UPDATE agents_meta SET display_to_user=FALSE WHERE id=%s", (hidden_here,))
    db_conn.commit()

    assert await recover_interrupted_turns_at_start(aops_pool, local) == [
        running_here,
        closed_here,
    ]

    rows = db_conn.execute(
        "SELECT id,status FROM agents_meta WHERE id IN (%s,%s,%s,%s,%s) ORDER BY id",
        (running_here, closed_here, running_elsewhere, idling_here, hidden_here),
    ).fetchall()
    db_conn.commit()
    assert dict(rows) == {
        running_here: "idling",
        closed_here: "idling",
        running_elsewhere: "running",
        idling_here: "idling",
        hidden_here: "idling",
    }
    assert db_conn.execute(
        "SELECT agent_id,status,payload->>'discard_reason' FROM inbound_messages "
        "WHERE kind='system_note' ORDER BY id"
    ).fetchall() == [
        (running_here, "done", "superseded_host_restart"),
        (running_here, "pending", None),
    ]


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


async def _assert_boundary_failure_rolls_back(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    machine: str,
    agent: int,
    status: str,
) -> None:
    with db_conn.transaction():
        _ = db_conn.execute(
            "ALTER TABLE agent_runtime_events ADD CONSTRAINT reject_repaired_boundary "
            "CHECK (kind <> 'turn_ended') NOT VALID"
        )
    try:
        with pytest.raises(psycopg.errors.CheckViolation, match="reject_repaired_boundary"):
            _ = await recover_interrupted_turns_at_start(aops_pool, machine)
        with db_conn.transaction():
            assert db_conn.execute(
                "SELECT status FROM agents_meta WHERE id=%s", (agent,)
            ).fetchone() == (status,)
            assert (
                db_conn.execute(
                    "SELECT id FROM inbound_messages WHERE agent_id=%s", (agent,)
                ).fetchall()
                == []
            )
    finally:
        with db_conn.transaction():
            _ = db_conn.execute(
                "ALTER TABLE agent_runtime_events DROP CONSTRAINT reject_repaired_boundary"
            )


async def _assert_boot_inbox_and_wakes(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    machine: str,
    agent: int,
    idle: int,
    status: str,
) -> None:
    notes = db_conn.execute(
        "SELECT agent_id, kind, source, status, payload->>'note_tag', content "
        "FROM inbound_messages WHERE agent_id IN (%s,%s) ORDER BY id",
        (agent, idle),
    ).fetchall()
    if status == "idling":
        assert notes == []
        assert await scan_rows(aops_pool, machine) == []
        return

    assert await scan_rows(aops_pool, machine) == [agent]
    [(recipient, kind, source, note_status, tag, content)] = notes
    assert (recipient, kind, source, note_status, tag) == (
        agent,
        "system_note",
        "system:restart",
        "pending",
        "lifecycle_restart",
    )
    assert "turn was unfinished" in content


@pytest.mark.parametrize(
    ("timed", "status"), [(True, "running"), (False, "running"), (True, "idling")]
)
async def test_host_restart_recovers_only_the_interrupted_turn(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, timed: bool, status: str
) -> None:
    machine = "crashed-host"
    agent = _agent_on(db_conn, machine_name=machine)
    idle = _agent_on(db_conn, machine_name=machine)
    context, turn = uuid4(), uuid4()
    at = datetime(2026, 11, 20, 14, 20, tzinfo=UTC)
    latest = at + timedelta(seconds=3) if timed else None
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agents_meta SET status=%s,last_admission_at=%s,last_active_at=%s,"
            "runtime_owner=%s,runtime_generation=%s WHERE id=%s",
            (status, at, at, uuid4(), uuid4(), agent),
        )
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
        await _assert_boundary_failure_rolls_back(db_conn, aops_pool, machine, agent, status)

    assert await recover_interrupted_turns_at_start(aops_pool, machine) == [agent]
    assert await recover_interrupted_turns_at_start(aops_pool, machine) == []
    async with aops_pool.connection() as conn:
        assert await dangling_turns(conn, agent_id=agent) == []
    assert db_conn.execute(
        "SELECT a.status,e.started_at,e.ended_at FROM agents_meta a "
        "JOIN agent_runtime_events e ON a.id=e.agent_id "
        "WHERE a.id=%s AND e.turn_id=%s AND e.kind='turn_ended'",
        (agent, turn),
    ).fetchall() == [("idling", latest, latest)]
    await _assert_boot_inbox_and_wakes(db_conn, aops_pool, machine, agent, idle, status)


if __name__ == "__main__":
    asyncio.run(_child_commit_and_kill())
