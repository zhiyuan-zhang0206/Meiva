from uuid import uuid4

import psycopg
import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import empty_checkpoint
from psycopg_pool import AsyncConnectionPool

from agent.db import claim_inbound_batch
from agent.db.native_stop import (
    claim_stall_request,
    claim_stop_request,
    fence_retired_stops,
    seal_unwound_stop,
)
from agent.ownership.tests.ownership_support import admit_owner, agent_row, insert
from agent.runtime.native.seal import (
    with_final_checkpoint_writes,
)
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
    StopReceipt,
)
from base.native_process.turn_identity import NativeTurn
from services.agent_runner.agent_host.daemon import build_checkpointer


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


async def test_native_stop_reuses_its_ticket_and_fences_it_on_new_admission(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, database_gate: ProcessDbGate
) -> None:
    agent = agent_row(db_conn)
    owner = await admit_owner(aops_pool, agent, database_gate)
    _ = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id, kind, source, content) "
        "VALUES (%s, 'interrupt', 'user', '')",
        (agent,),
    )
    db_conn.commit()

    ticket = await claim_stop_request(aops_pool, owner, 1, None)
    assert ticket is not None and ticket.source == "user"
    assert await claim_stop_request(aops_pool, owner, 1, None) == ticket
    assert await claim_stop_request(aops_pool, owner, 2, None) is None

    await fence_retired_stops(aops_pool, owner, 2)
    assert _status(db_conn, ticket.command_id) == ("done",)
    assert db_conn.execute(
        "SELECT payload->>'native_stop_result' FROM inbound_messages WHERE id=%s",
        (ticket.command_id,),
    ).fetchone() == ("fenced",)


async def test_host_stall_claim_and_unwind_keep_system_attribution(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, database_gate: ProcessDbGate
) -> None:
    agent = agent_row(db_conn)
    owner = await admit_owner(aops_pool, agent, database_gate)
    ticket = await claim_stall_request(aops_pool, owner, 1, 2.0)
    assert (ticket.kind, ticket.source, ticket.reason, ticket.scope) == (
        "stall",
        "system:stall_guard",
        "system",
        "foreground",
    )
    assert _status(db_conn, ticket.command_id) == ("claimed",)
    receipt = StopReceipt(request=ticket, state="stopped")
    assert owner.write_lease is not None

    async def no_stop(_: object) -> None:
        return None

    turn = NativeTurn(agent, owner.write_lease.id, 1, no_stop, generation=owner.generation)
    stale = ticket.model_copy(update={"generation": uuid4()})
    assert not turn.accept_stop(stale)
    assert not turn.accept_stop(ticket.model_copy(update={"turn": 2}))
    await seal_unwound_stop(aops_pool, owner, StopReceipt(request=stale, state="stopped"), None)
    assert _status(db_conn, ticket.command_id) == ("claimed",)
    assert turn.accept_stop(ticket)
    assert not turn.accept_stop(ticket)
    for _retry in range(2):
        await seal_unwound_stop(aops_pool, owner, receipt, ticket)
    assert _status(db_conn, ticket.command_id) == ("done",)
    assert db_conn.execute(
        "SELECT payload->>'native_stop_result' FROM inbound_messages WHERE id=%s",
        (ticket.command_id,),
    ).fetchone() == ("stopped",)


async def test_queued_interrupt_before_second_bind_has_lost_its_target(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, database_gate: ProcessDbGate
) -> None:
    agent = agent_row(db_conn)
    owner = await admit_owner(aops_pool, agent, database_gate)
    row = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id, kind, source, content, payload) "
        "SELECT id, 'interrupt', 'user', '', jsonb_build_object('native_stop_target', "
        "jsonb_build_object('lease_id', write_lease_id, 'generation', runtime_generation, "
        "'admission_at', last_admission_at)) FROM agents_meta WHERE id=%s RETURNING id",
        (agent,),
    ).fetchone()
    assert row is not None
    db_conn.commit()
    await fence_retired_stops(aops_pool, owner, 2)
    assert await claim_stop_request(aops_pool, owner, 2, None) is None
    assert db_conn.execute(
        "SELECT status, payload->>'native_stop_result' FROM inbound_messages WHERE id=%s", row
    ).fetchone() == ("done", "target_gone")


async def test_stop_claim_cannot_overtake_the_durable_lifecycle_head(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, database_gate: ProcessDbGate
) -> None:
    agent = agent_row(db_conn)
    owner = await admit_owner(aops_pool, agent, database_gate)
    restart = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id,kind,source,content) "
        "VALUES (%s,'restart','user','') RETURNING id",
        (agent,),
    ).fetchone()
    assert restart is not None
    _ = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id,kind,source,content) "
        "VALUES (%s,'restart','user','')",
        (agent,),
    )
    db_conn.commit()
    assert await claim_stop_request(aops_pool, owner, 1, None) is None

    _ = db_conn.execute(
        "UPDATE inbound_messages SET created_at=now()-interval '1 minute' WHERE id=%s", restart
    )
    db_conn.commit()
    ticket = await claim_stop_request(aops_pool, owner, 1, None)
    assert ticket is not None and ticket.command_id == restart[0]
    [head] = await claim_inbound_batch(aops_pool, agent, incarnation=owner)
    assert head.id == ticket.command_id and head.durable_lifecycle
