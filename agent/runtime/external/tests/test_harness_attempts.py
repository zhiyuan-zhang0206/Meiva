import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import cast, override

import psycopg
import pytest
from psycopg.abc import PQGen
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool

from agent.db import claim_inbound_batch
from agent.ownership.inbound import RuntimeOwnershipLostError
from agent.ownership.tests.ownership_support import admit_owner, agent_row
from agent.runtime.external.harness_foreground import Handed, merge_handed
from agent.runtime.external.harness_inbox import (
    claimed_deliverable,
    defer_reconciliation,
    peek_head_batch,
    requeue_handed,
    reserve_head_batch,
    settle_stale_interrupts,
)
from agent.runtime.external.submission import commit_handed, mark_input_group
from agent.runtime.external.tests.harness_support import insert_row, row_status, scalar
from base.agents.context import MeivaContext
from base.agents.messages.harness_input_key import (
    external_input_is_confirmed,
    external_preparation_key,
    external_wire_input_key,
)
from base.agents.messages.inbound import (
    EXTERNAL_ATTEMPT_EPOCH,
    EXTERNAL_RESERVATION_FIELD,
    ClaimedInbound,
)
from base.db.code_version_gate import ProcessDbGate
from base.db.tests.lost_ack import AsyncLostAckPool
from base.host.boundary.json_values import is_object_dict


async def _stage(ctx: MeivaContext, agent: int) -> tuple[Handed, list[ClaimedInbound]]:
    rows = await reserve_head_batch(ctx, agent, direct=True)
    handed = merge_handed(
        [
            (
                replace(Handed.from_claim(row), key=external_wire_input_key(row.id, row.payload)),
                False,
            )
            for row in rows
        ]
    )
    _ = await mark_input_group(
        ctx, agent, handed.row_ids, handed.key, direct=True, attempts=handed.attempts
    )
    return handed, rows


async def test_late_acceptance_cannot_settle_a_new_claim_or_part_of_a_cohort(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    agent = agent_row(db_conn)
    owner = await admit_owner(aops_pool, agent, database_gate)
    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=owner)
    first = insert_row(db_conn, agent, "chat", "user", "same text")
    second = insert_row(db_conn, agent, "chat", "user", "same text")
    old, rows = await _stage(ctx, agent)
    assert old.row_ids == (first, second)

    await requeue_handed(ctx, agent, [replace(Handed.from_claim(rows[0]), key=old.key)])
    fresh, _ = await _stage(ctx, agent)
    assert fresh.key != old.key
    assert (external_preparation_key(fresh.key), fresh.row_ids) == (old.key, (first,))

    assert await commit_handed(ctx, agent, [old], direct=True) == frozenset()
    # meiva:link agent/graph/docs/harness-foreground.md
    wrong_claim = replace(fresh, attempts=(old.attempts[0],))
    assert await commit_handed(ctx, agent, [wrong_claim], direct=True) == frozenset()
    await requeue_handed(ctx, agent, [old])
    assert (row_status(db_conn, first), row_status(db_conn, second)) == ("claimed", "pending")
    assert await defer_reconciliation(ctx, agent, [old]) == []

    assert await commit_handed(ctx, agent, [fresh], direct=True) == {first}
    assert await commit_handed(ctx, agent, [fresh], direct=True) == {first}
    epoch = owner.write_lease.epoch if owner.write_lease else None
    _assert_confirmed(db_conn, first, fresh.key, epoch)


def _assert_confirmed(
    db_conn: psycopg.Connection, inbound: int, key: str, epoch: int | None
) -> None:
    assert row_status(db_conn, inbound) == "done"
    row = db_conn.execute("SELECT payload FROM inbound_messages WHERE id=%s", (inbound,)).fetchone()
    payload = scalar(row)
    assert is_object_dict(payload)
    assert external_input_is_confirmed(payload, key, epoch)


async def test_foreground_recovery_reads_only_attempts_from_its_active_epoch(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    agent = agent_row(db_conn)
    _ = db_conn.execute("UPDATE agents_meta SET harness='antigravity' WHERE id=%s", (agent,))
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id, seq, harness, switched_by, started_at) "
        "VALUES (%s, 1, 'antigravity', 'birth', now())",
        (agent,),
    )
    db_conn.commit()
    owner = await admit_owner(aops_pool, agent, database_gate)
    assert owner.write_lease is not None and owner.write_lease.epoch == 1
    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=owner)
    old = insert_row(db_conn, agent, "chat", "user", "repeated input")
    current = insert_row(db_conn, agent, "chat", "user", "repeated input")
    async with aops_pool.connection() as conn:
        _ = await conn.execute(
            "UPDATE inbound_messages SET status='claimed', claimed_at=now(), "
            "payload=jsonb_build_object(%s::text, CASE WHEN id=%s THEN 0 ELSE 1 END) "
            "WHERE id=ANY(%s)",
            (EXTERNAL_ATTEMPT_EPOCH, old, [old, current]),
        )
    recovered = await claimed_deliverable(ctx, agent, include_deferred=True, direct=True)
    assert [row.id for row in recovered] == [current]
    assert row_status(db_conn, old) == "claimed"


async def test_reservation_commit_without_ack_replays_only_after_safe_requeue(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    agent = agent_row(db_conn)
    owner = await admit_owner(aops_pool, agent, database_gate)
    assert owner.write_lease is not None
    item = insert_row(db_conn, agent, "chat", "user", "one logical input")

    class ClaimPoolWithoutAcknowledgement(AsyncLostAckPool):
        timeout = aops_pool.timeout

    lost_ack = ClaimPoolWithoutAcknowledgement(aops_pool)
    interrupted = MeivaContext(
        ops_pool=cast(AsyncConnectionPool, lost_ack), original_incarnation=owner
    )
    with pytest.raises(psycopg.OperationalError, match="lost acknowledgement after commit"):
        _ = await reserve_head_batch(interrupted, agent, direct=True)

    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=owner)
    assert await reserve_head_batch(ctx, agent, direct=True) == []
    recovered = await claimed_deliverable(ctx, agent, include_deferred=True, direct=True)
    assert [row.id for row in recovered] == [item]
    assert recovered[0].payload is not None
    assert recovered[0].payload.get(EXTERNAL_RESERVATION_FIELD) is True
    await requeue_handed(ctx, agent, [Handed.from_claim(recovered[0])])
    retry = await reserve_head_batch(ctx, agent, direct=True)
    assert [row.id for row in retry] == [item]
    assert retry[0].claimed_at != recovered[0].claimed_at


async def test_reserve_refuses_changed_epoch_session_and_leaves_input_pending(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    agent = agent_row(db_conn)
    _ = db_conn.execute("UPDATE agents_meta SET harness='antigravity' WHERE id=%s", (agent,))
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs(agent_id, seq, harness, switched_by, session_id) "
        "VALUES (%s, 1, 'antigravity', 'birth', 'old-session')",
        (agent,),
    )
    db_conn.commit()
    owner = await admit_owner(aops_pool, agent, database_gate)
    assert owner.write_lease is not None
    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=owner)
    item = insert_row(db_conn, agent, "chat", "user", "never reserve with a stale route")
    _ = db_conn.execute("SELECT id FROM agents_meta WHERE id=%s FOR UPDATE", (agent,))
    reserve = asyncio.create_task(reserve_head_batch(ctx, agent, direct=True))
    try:
        async with asyncio.timeout(1), aops_pool.connection() as observer:
            while True:
                blocking = await observer.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                    "WHERE wait_event_type='Lock' AND %s = ANY(pg_blocking_pids(pid)))",
                    (db_conn.info.backend_pid,),
                )
                if await blocking.fetchone() == (True,):
                    break
                await asyncio.sleep(0.005)
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET session_id='new-session' WHERE agent_id=%s AND seq=1",
            (agent,),
        )
        db_conn.commit()
        with pytest.raises(RuntimeOwnershipLostError, match="no longer owns"):
            _ = await reserve
        assert row_status(db_conn, item) == "pending"
    finally:
        db_conn.rollback()
        if not reserve.done():
            _ = reserve.cancel()
            _ = await asyncio.gather(reserve, return_exceptions=True)


@pytest.mark.parametrize("direct", [True, False])
async def test_hosted_reservation_sends_lock_claim_and_commit_in_one_query(
    db_conn: psycopg.Connection,
    db_url: str,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
    direct: bool,
) -> None:
    agent = agent_row(db_conn)
    owner = await admit_owner(aops_pool, agent, database_gate)
    item = insert_row(db_conn, agent, "chat", "user", "one dispatch")
    waits = 0

    class ObservedConnection(psycopg.AsyncConnection[TupleRow]):
        @override
        async def wait[Result](self, gen: PQGen[Result], interval: float = 0.1) -> Result:
            nonlocal waits
            waits += 1
            return await super().wait(gen, interval)

    async with await ObservedConnection.connect(db_url, autocommit=True) as conn:

        class ObservedPool:
            timeout = aops_pool.timeout

            @asynccontextmanager
            async def connection(
                self, timeout: float | None = None
            ) -> AsyncGenerator[ObservedConnection]:
                yield conn

        ctx = MeivaContext(
            ops_pool=cast(AsyncConnectionPool, ObservedPool()), original_incarnation=owner
        )
        reserved = await reserve_head_batch(ctx, agent, direct=direct)
        assert conn.info.transaction_status is psycopg.pq.TransactionStatus.IDLE
        assert waits == 1
    assert [row.id for row in reserved] == [item]
    row = reserved[0]
    assert bool(row.payload and row.payload.get(EXTERNAL_RESERVATION_FIELD)) is direct


async def test_ordinary_head_hint_keeps_restart_and_recovery_on_the_control_path(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    agent = agent_row(db_conn)
    owner = await admit_owner(aops_pool, agent, database_gate)
    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=owner)
    first = insert_row(db_conn, agent, "chat", "user", "queue head")
    head = await peek_head_batch(ctx, agent, direct=True, ordinary_pending_only=True)
    assert [item.id for item in head] == [first]

    restart = insert_row(db_conn, agent, "restart", "system", "restart after the read")
    assert await reserve_head_batch(ctx, agent, direct=True) == []
    assert row_status(db_conn, first) == "pending"
    assert await peek_head_batch(ctx, agent, direct=True, ordinary_pending_only=True) == []
    _ = db_conn.execute("UPDATE inbound_messages SET status='done' WHERE id=%s", (restart,))
    db_conn.commit()

    stop = insert_row(db_conn, agent, "interrupt", "system", "late control")
    _ = db_conn.execute(
        "UPDATE inbound_messages SET payload=jsonb_build_object('native_stop_target','{}'::jsonb), "
        "created_at=(SELECT created_at - interval '1 second' FROM inbound_messages WHERE id=%s) "
        "WHERE id=%s",
        (first, stop),
    )
    db_conn.commit()
    assert not await settle_stale_interrupts(ctx, agent, check_ordinary_queue=True)
    assert row_status(db_conn, stop) == "pending"
    claimed = await claim_inbound_batch(
        aops_pool, agent, deliverable_by_harness=True, incarnation=owner
    )
    assert [item.id for item in claimed] == [stop]
    assert claimed[0].payload is not None
    assert claimed[0].payload.get("native_stop_result") == "target_gone"

    prior = await reserve_head_batch(ctx, agent, direct=True)
    assert [item.id for item in prior] == [first]
    second = insert_row(db_conn, agent, "chat", "user", "wait for recovery")
    assert await peek_head_batch(ctx, agent, direct=True, ordinary_pending_only=True) == []
    recovered = await claimed_deliverable(ctx, agent, include_deferred=True, direct=True)
    assert [item.id for item in recovered] == [first]
    assert row_status(db_conn, second) == "pending"
