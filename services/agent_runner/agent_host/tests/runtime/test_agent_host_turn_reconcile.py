import psycopg
import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import empty_checkpoint
from psycopg_pool import AsyncConnectionPool

from agent.db import claim_inbound_batch
from agent.ownership.tests.ownership_support import admit_owner, agent_row, insert
from base.agents.birth.spawn import latest_checkpoint_id
from base.agents.history.checkpoint import alatest_checkpoint_id
from base.agents.history.delta_read_compat import bind_checkpoint_incarnation
from base.db.code_version_gate import ProcessDbGate
from base.native_process.runtime_incarnation import (
    NATIVE_CHECKPOINT_CHANNEL,
    CheckpointSeal,
    ClaimAttempt,
    RowDisposition,
    RowVerdict,
)
from services.agent_runner.agent_host.daemon import build_checkpointer
from services.agent_runner.agent_host.invocation.native_checkpoint import (
    with_final_checkpoint_writes,
)


def _status(conn: psycopg.Connection, row_id: int) -> object:
    return conn.execute("SELECT status FROM inbound_messages WHERE id=%s", (row_id,)).fetchone()


def _reject_seal(conn: psycopg.Connection) -> None:
    # meiva:link services/docs/agent_runner_side/checkpoint-writes.md
    _ = conn.execute(
        "CREATE FUNCTION reject_native_seal() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN "
        "IF NOT EXISTS (SELECT 1 FROM checkpoints WHERE checkpoint_id='zz-final' "
        "AND metadata->'native_checkpoint'->>'final'='true') THEN "
        "RAISE EXCEPTION 'candidate was not saved first'; END IF; "
        "IF NOT EXISTS (SELECT 1 FROM checkpoint_writes WHERE checkpoint_id='aa-mid-tool' "
        "AND task_id='final-task') THEN RAISE EXCEPTION 'final writes were omitted'; END IF; "
        "PERFORM pg_terminate_backend(pg_backend_pid()); "
        "PERFORM pg_sleep(1); "
        "RAISE EXCEPTION 'backend survived termination'; END $$; "
        "CREATE TRIGGER reject_native_seal BEFORE UPDATE OF status ON inbound_messages "
        "FOR EACH ROW WHEN (OLD.status='claimed' AND NEW.status='done') "
        "EXECUTE FUNCTION reject_native_seal()"
    )
    conn.commit()


async def test_save_to_seal_failure_keeps_both_latest_and_fork_at_the_committed_cut(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, database_gate: ProcessDbGate
) -> None:
    agent = agent_row(db_conn)
    owner = await admit_owner(aops_pool, agent, database_gate)
    assert owner.write_lease is not None
    first = insert(db_conn, agent)
    [claimed] = await claim_inbound_batch(aops_pool, agent, incarnation=owner)
    assert claimed.id == first and claimed.claimed_at is not None
    fresh = insert(db_conn, agent)
    assert [row.id for row in await claim_inbound_batch(aops_pool, agent, incarnation=owner)] == [
        fresh
    ]

    saver = await build_checkpointer(aops_pool, checkpoint_interval=1)
    config: RunnableConfig = bind_checkpoint_incarnation(
        {"configurable": {"thread_id": str(agent), "checkpoint_ns": ""}}, owner
    )
    prefix = empty_checkpoint()
    prefix["id"] = "aa-mid-tool"
    previous = with_final_checkpoint_writes(
        await saver.aput(config, prefix, {"source": "loop", "step": 1}, {})
    )
    final = empty_checkpoint()
    final["id"] = "zz-final"
    final["channel_versions"] = {NATIVE_CHECKPOINT_CHANNEL: "1"}
    final["channel_values"] = {
        NATIVE_CHECKPOINT_CHANNEL: CheckpointSeal(
            agent_id=agent,
            lease_id=owner.write_lease.id,
            turn=1,
            final=True,
            verdicts=(
                RowVerdict(
                    attempt=ClaimAttempt(row_id=first, claimed_at=claimed.claimed_at),
                    disposition=RowDisposition.CONSUME,
                ),
            ),
        ).model_dump(mode="json"),
    }
    await saver.aput_writes(
        previous, [*final["channel_values"].items(), ("messages", [])], "final-task"
    )
    try:
        _reject_seal(db_conn)
        with pytest.raises(psycopg.OperationalError):
            await saver.aput(
                previous, final, {"source": "loop", "step": 2}, final["channel_versions"]
            )

        assert await alatest_checkpoint_id(aops_pool, str(agent)) == prefix["id"]
        with db_conn.cursor() as cursor:
            assert latest_checkpoint_id(cursor, agent) == prefix["id"]
        assert db_conn.execute(
            "SELECT count(*) FROM checkpoint_writes WHERE thread_id=%s AND task_id='final-task'",
            (str(agent),),
        ).fetchone() == (0,)
        assert _status(db_conn, first) == ("claimed",)
        assert _status(db_conn, fresh) == ("claimed",)
    finally:
        _ = db_conn.execute("DROP TRIGGER reject_native_seal ON inbound_messages")
        _ = db_conn.execute("DROP FUNCTION reject_native_seal()")
        db_conn.commit()

    for _retry in range(2):
        _ = await saver.aput(
            previous, final, {"source": "loop", "step": 2}, final["channel_versions"]
        )
    assert await alatest_checkpoint_id(aops_pool, str(agent)) == final["id"]
    with db_conn.cursor() as cursor:
        assert latest_checkpoint_id(cursor, agent) == final["id"]
    assert _status(db_conn, first) == ("done",)
    assert _status(db_conn, fresh) == ("claimed",)
