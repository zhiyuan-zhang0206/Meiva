from collections.abc import Sequence
from dataclasses import replace

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.tests.ownership_support import admit_owner, agent_row
from agent.runtime.external.harness_foreground import Handed, merge_handed
from agent.runtime.external.harness_inbox import (
    claimed_deliverable,
    defer_reconciliation,
    requeue_handed,
    reserve_head_batch,
)
from agent.runtime.external.submission import commit_handed, mark_input_group
from agent.runtime.external.tests.harness_support import insert_row, row_status, scalar
from base.agents.context import MeivaContext
from base.agents.messages.harness_input_key import (
    external_input_is_confirmed,
    external_preparation_key,
    external_wire_input_key,
)
from base.agents.messages.inbound import EXTERNAL_ATTEMPT_EPOCH, ClaimedInbound
from base.db.code_version_gate import ProcessDbGate
from base.host.boundary.json_values import is_object_dict
from base.lm.harness import TurnStarted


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


async def test_recovered_input_commits_its_acknowledgement_with_the_inbox(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    agent = agent_row(db_conn)
    owner = await admit_owner(aops_pool, agent, database_gate)
    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=owner)
    inbound = insert_row(db_conn, agent, "chat", "user", "accepted after restart")
    handed, _ = await _stage(ctx, agent)
    calls: list[tuple[int, ...]] = []
    hints: list[int] = []
    fail = True

    async def seal(
        conn: psycopg.AsyncConnection,
        session_id: str | None,
        turn: TurnStarted | None,
        inbound_ids: Sequence[int],
    ) -> int:
        assert session_id is None and turn is None
        row = await (
            await conn.execute("SELECT status FROM inbound_messages WHERE id=%s", (inbound,))
        ).fetchone()
        assert row == ("done",)
        calls.append(tuple(inbound_ids))
        if fail:
            raise RuntimeError("index unavailable")
        return 17

    async def publish(head: int) -> None:
        assert row_status(db_conn, inbound) == "done"
        hints.append(head)

    ctx = replace(ctx, seal_external_input_ack=seal, publish_external_input_ack=publish)
    with pytest.raises(RuntimeError, match="index unavailable"):
        _ = await commit_handed(ctx, agent, [handed], direct=True)
    assert row_status(db_conn, inbound) == "claimed"
    fail = False
    assert await commit_handed(ctx, agent, [handed], direct=True) == {inbound}
    assert await commit_handed(ctx, agent, [handed], direct=True) == {inbound}
    assert row_status(db_conn, inbound) == "done"
    assert calls == [(inbound,), (inbound,)]
    assert hints == [17]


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
