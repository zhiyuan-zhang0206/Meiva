from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime, apply_hosted_lifecycle
from agent.ownership.tests.ownership_support import insert
from base.db import Database, create_agent
from base.db.tests.lost_ack import AsyncLostAckPool


def _agent(conn: psycopg.Connection) -> int:
    agent_id = create_agent(conn)
    with conn.transaction():
        _ = conn.execute(
            "INSERT INTO agents_meta(id,status,machine) VALUES(%s,'idling','receipt-test')",
            (agent_id,),
        )
    insert(conn, agent_id)
    return agent_id


async def test_admission_commit_receipt_keeps_the_original_lease(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, database: Database
) -> None:
    agent_id, owner, attempt = _agent(db_conn), uuid4(), uuid4()
    lost_ack = AsyncLostAckPool(aops_pool)
    grant = await admit_hosted_runtime(
        lost_ack, agent_id, "receipt-test", owner, db=database, admission_attempt_id=attempt
    )
    assert lost_ack.lost and grant is not None and grant.write_lease is not None
    replacement = await admit_hosted_runtime(
        aops_pool, agent_id, "receipt-test", owner, db=database
    )
    assert replacement is not None and replacement.write_lease is not None
    assert replacement.write_lease.id != grant.write_lease.id
    assert (
        await admit_hosted_runtime(
            aops_pool, agent_id, "receipt-test", owner, db=database, admission_attempt_id=attempt
        )
        == grant
    )
    assert db_conn.execute(
        "SELECT write_lease_id FROM agents_meta WHERE id=%s", (agent_id,)
    ).fetchone() == (replacement.write_lease.id,)
    assert db_conn.execute(
        "SELECT count(*) FROM audit_events WHERE agent_id=%s "
        "AND attributes->>'admission_attempt_id'=%s",
        (agent_id, str(attempt)),
    ).fetchone() == (1,)
    db_conn.commit()


@pytest.mark.parametrize("kind", ["restart", "terminate"])
async def test_lifecycle_commit_receipt_restores_post_commit_facts(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, database: Database, kind: str
) -> None:
    parent, agent_id = _agent(db_conn), _agent(db_conn)
    owner = await admit_hosted_runtime(aops_pool, agent_id, "receipt-test", uuid4(), db=database)
    assert owner is not None and owner.write_lease is not None
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agents_meta SET spawner=%s,session_index=15 WHERE id=%s",
            (f"agent:{parent}", agent_id),
        )
        command = db_conn.execute(
            "INSERT INTO inbound_messages(agent_id, content, kind, source, status) "
            "VALUES(%s, '', %s, 'self', 'claimed') RETURNING id",
            (agent_id, kind),
        ).fetchone()
    assert command is not None and isinstance(command[0], int)
    lost_ack = AsyncLostAckPool(aops_pool)
    applied = await apply_hosted_lifecycle(lost_ack, owner, resume_turn=True)
    assert lost_ack.lost and applied is not None and applied.kind == kind
    assert (
        await apply_hosted_lifecycle(aops_pool, owner, resume_turn=True, command_id=command[0])
        == applied
    )
    if kind == "restart":
        assert db_conn.execute(
            "SELECT count(*) FROM inbound_messages "
            "WHERE agent_id=%s AND kind='system_note' AND status='pending'",
            (agent_id,),
        ).fetchone() == (1,)
    else:
        assert applied.shell_cutoff is not None
        assert db_conn.execute(
            "SELECT count(*) FROM inbound_messages WHERE agent_id=%s "
            "AND payload->>'note_tag'='agent_terminated'",
            (parent,),
        ).fetchone() == (0,)
    db_conn.commit()
