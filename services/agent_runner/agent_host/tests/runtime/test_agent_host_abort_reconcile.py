from uuid import uuid4

import psycopg
import pytest
from langgraph.checkpoint.base import empty_checkpoint
from psycopg_pool import AsyncConnectionPool

from agent.db import claim_inbound_batch
from agent.ownership.hosted import admit_hosted_runtime
from agent.ownership.tests.ownership_support import admit_owner, agent_row, insert
from agent.startup import consume_claimed_inbounds
from base.agents.history.delta_read_compat import bind_checkpoint_incarnation
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.native_process.runtime_incarnation import (
    NATIVE_CHECKPOINT_CHANNEL,
    CheckpointSeal,
    ClaimAttempt,
    RowDisposition,
    RowVerdict,
)
from services.agent_runner.agent_host.daemon import build_checkpointer


@pytest.mark.parametrize("has_proof", [False, True])
async def test_cold_reconstruction_uses_retired_evidence_and_preserves_new_reservation(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    database_gate: ProcessDbGate,
    has_proof: bool,
) -> None:
    agent = agent_row(db_conn)
    first = await admit_owner(aops_pool, agent, database_gate)
    old = insert(db_conn, agent)
    [row] = await claim_inbound_batch(aops_pool, agent, incarnation=first)
    assert row.id == old and row.claimed_at is not None and first.write_lease is not None
    if has_proof:
        evidence = CheckpointSeal(
            agent_id=agent,
            lease_id=first.write_lease.id,
            turn=1,
            final=False,
            verdicts=(
                RowVerdict(
                    attempt=ClaimAttempt(row_id=old, claimed_at=row.claimed_at),
                    disposition=RowDisposition.CONSUME,
                ),
            ),
        )
        saver = await build_checkpointer(aops_pool, checkpoint_interval=1)
        checkpoint = empty_checkpoint()
        checkpoint["channel_versions"] = {NATIVE_CHECKPOINT_CHANNEL: "1"}
        checkpoint["channel_values"] = {NATIVE_CHECKPOINT_CHANNEL: evidence.model_dump(mode="json")}
        _ = await saver.aput(
            bind_checkpoint_incarnation(
                {"configurable": {"thread_id": str(agent), "checkpoint_ns": ""}}, first
            ),
            checkpoint,
            {"source": "loop", "step": 1},
            checkpoint["channel_versions"],
        )
    second = await admit_hosted_runtime(aops_pool, agent, "claim-test", uuid4(), db=database)
    assert second is not None and second.generation != first.generation
    fresh = insert(db_conn, agent)
    assert [row.id for row in await claim_inbound_batch(aops_pool, agent, incarnation=second)] == [
        fresh
    ]

    for _retry in range(2):
        await consume_claimed_inbounds(aops_pool, agent, incarnation=second, unknown_execution=True)
    assert db_conn.execute(
        "SELECT id, status, payload->'native_execution_unknown', payload->>'harness_reconcile_deferred' "
        "FROM inbound_messages WHERE agent_id=%s ORDER BY id",
        (agent,),
    ).fetchall() == [
        (old, "done", None, None) if has_proof else (old, "claimed", True, "native"),
        (fresh, "claimed", None, "native"),
    ]
    if has_proof:
        assert second.write_lease is not None
        assert db_conn.execute(
            "SELECT metadata->>'native_recovered_by' FROM checkpoints WHERE thread_id=%s",
            (str(agent),),
        ).fetchone() == (str(second.write_lease.id),)
