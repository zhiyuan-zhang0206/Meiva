import asyncio
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from typing import Literal

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool, ConnectionPool

from agent.db import claim_inbound_batch
from agent.ownership.hosted import apply_hosted_lifecycle, settle_hosted_runtime
from agent.ownership.tests.ownership_support import (
    admit_owner,
    agent_row,
    insert,
    insert_lifecycle_command,
)
from base.db.code_version_gate import ProcessDbGate
from base.deploy.schema.tests.migration_support import without_write_lease
from base.events.live.bus import EventBus
from base.host.boundary.json_values import is_object_dict
from base.native_process.runtime_incarnation import RuntimeIncarnation
from ops.lifecycle.termination import force_terminate_transaction

type Exit = Literal["idle", "restart", "terminate", "force"]


def _snapshot(
    conn: psycopg.Connection, agent_id: int
) -> tuple[tuple[object, ...] | None, list[tuple[object, ...]]]:
    with conn.transaction():
        owner = conn.execute(
            "SELECT status, runtime_generation, runtime_owner, to_jsonb(m)->>'write_lease_id' "
            "FROM agents_meta m WHERE id=%s",
            (agent_id,),
        ).fetchone()
        rows = conn.execute(
            "SELECT id, status, kind, payload, claimed_at FROM inbound_messages "
            "WHERE agent_id=%s ORDER BY id",
            (agent_id,),
        ).fetchall()
    return owner, rows


@contextmanager
def _fail_release_at_commit(conn: psycopg.Connection) -> Generator[None]:
    with conn.transaction():
        _ = conn.execute("""
            CREATE FUNCTION refuse_native_release_commit() RETURNS trigger LANGUAGE plpgsql AS $body$
            BEGIN RAISE EXCEPTION 'native release commit refused'; END
            $body$;
            CREATE CONSTRAINT TRIGGER refuse_native_release_commit AFTER UPDATE ON inbound_messages
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
            WHEN ((NEW.kind='interrupt' AND NEW.payload->>'native_stop_result' IS NOT NULL)
               OR (NEW.kind='chat' AND OLD.status='claimed' AND NEW.status='done'))
            EXECUTE FUNCTION refuse_native_release_commit()
        """)
    try:
        yield
    finally:
        with conn.transaction():
            _ = conn.execute("DROP TRIGGER refuse_native_release_commit ON inbound_messages")
            _ = conn.execute("DROP FUNCTION refuse_native_release_commit()")


def _enqueue_stop(conn: psycopg.Connection, agent_id: int) -> int:
    with conn.transaction():
        row = conn.execute(
            "INSERT INTO inbound_messages (agent_id, kind, source, content, payload) "
            "SELECT id, 'interrupt', 'user', '', jsonb_build_object('native_stop_target', "
            "jsonb_build_object('lease_id',write_lease_id,'generation',runtime_generation,"
            "'admission_at',last_admission_at)) FROM agents_meta WHERE id=%s RETURNING id",
            (agent_id,),
        ).fetchone()
    assert row is not None and isinstance(row[0], int)
    return row[0]


async def _release(
    pool: AsyncConnectionPool,
    bus: EventBus,
    url: str,
    owner: RuntimeIncarnation,
    kind: Exit,
    command: int | None,
) -> None:
    match kind:
        case "idle":
            assert await settle_hosted_runtime(pool, owner, bus=bus, legacy_claims="completed")
        case "force":
            with ConnectionPool[psycopg.Connection](url, min_size=1, max_size=1) as sync_pool:
                _ = await asyncio.to_thread(
                    force_terminate_transaction, owner.agent_id, sync_pool, source="user"
                )
        case "restart" | "terminate":
            assert command is not None
            assert await apply_hosted_lifecycle(pool, owner, command_id=command, resume_turn=True)


@pytest.fixture(params=["expanded", "pre-lease"])
def lease_expanded(request: pytest.FixtureRequest, db_conn: psycopg.Connection) -> Iterator[bool]:
    if request.param == "pre-lease":
        with without_write_lease(db_conn):
            yield False
    else:
        yield True


@pytest.mark.parametrize("kind", ["idle", "restart", "terminate", "force"])
async def test_native_claim_release_rolls_back_if_commit_fails(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
    database_gate: ProcessDbGate,
    db_url: str,
    kind: Exit,
    lease_expanded: bool,
) -> None:
    agent_id = agent_row(db_conn)
    owner = await admit_owner(aops_pool, agent_id, database_gate)
    assert (owner.write_lease is not None) is lease_expanded
    chat = insert(db_conn, agent_id)
    assert [
        row.id for row in await claim_inbound_batch(aops_pool, agent_id, incarnation=owner)
    ] == [chat]
    command = None
    if kind in {"restart", "terminate"}:
        command = insert_lifecycle_command(db_conn, agent_id, kind)
        assert [
            row.id for row in await claim_inbound_batch(aops_pool, agent_id, incarnation=owner)
        ] == [command]
    stop = _enqueue_stop(db_conn, agent_id) if lease_expanded else None
    initial = _snapshot(db_conn, agent_id)
    assert initial[0] is not None and initial[0][0] == "running"
    with _fail_release_at_commit(db_conn):
        with pytest.raises(psycopg.errors.RaiseException, match="native release commit refused"):
            await _release(aops_pool, event_bus, db_url, owner, kind, command)
        assert _snapshot(db_conn, agent_id) == initial

    await _release(aops_pool, event_bus, db_url, owner, kind, command)
    _assert_release(_snapshot(db_conn, agent_id), initial[1][0], kind, stop)


def _assert_release(
    snapshot: tuple[tuple[object, ...] | None, list[tuple[object, ...]]],
    initial_chat: tuple[object, ...],
    kind: Exit,
    stop: int | None,
) -> None:
    final_owner, final_rows = snapshot
    assert final_owner is not None
    assert final_owner[0] == ("idling" if kind in {"idle", "restart"} else "terminated")
    if stop is not None:
        receipt = next(row for row in final_rows if row[0] == stop)
        expected = "target_gone" if kind in {"idle", "terminate"} else "fenced"
        assert receipt[1] == "done" and is_object_dict(receipt[3])
        assert receipt[3].get("native_stop_result") == expected
        assert final_rows[0] == initial_chat
    else:
        assert final_rows[0][1] == "done"
        assert final_rows[0][3] == (
            None if kind == "idle" else {"consumed_without_execution": True}
        )
