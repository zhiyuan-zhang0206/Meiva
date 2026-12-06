from datetime import UTC, datetime
from hashlib import sha256
from typing import LiteralString, cast
from uuid import UUID, uuid4

import psycopg

from base.agents.history.runtime_locators import source_key
from base.agents.runtime_events.model import key_bytes
from base.db.tests.identity_rows import create_agent
from base.deploy.schema.tests.migration_support import SCHEMA_SQL, throwaway_database
from scripts.data_plane_ops.close_idle_runtime_turns import apply_plan, preview


def _event(
    conn: psycopg.Connection, agent: int, context: UUID, turn: UUID, seq: int, kind: str
) -> None:
    key = source_key(agent, str(context), str(turn), kind)
    _ = conn.execute(
        """
        INSERT INTO agent_runtime_events(
            agent_id, seq, epoch, context_id, turn_id, kind, source_key,
            semantic_digest, provenance, visible, quote_eligible
        ) VALUES (%s, %s, 0, %s, %s, %s, %s, %s, 'host', true, false)
        """,
        (agent, seq, context, turn, kind, key_bytes(key), sha256(key.encode()).digest()),
    )


def _seed(conn: psycopg.Connection, *, status: str = "idling") -> tuple[int, UUID, UUID]:
    agent = create_agent(conn)
    context, turn = uuid4(), uuid4()
    with conn.transaction():
        _ = conn.execute(
            "INSERT INTO agents_meta(id,status,machine,harness) VALUES (%s,%s,'ubuntu','meiva')",
            (agent, status),
        )
        _ = conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by,started_at) "
            "VALUES (%s,0,'meiva','birth',CURRENT_TIMESTAMP)",
            (agent,),
        )
        _ = conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active,last_seq) "
            "VALUES (%s,0,%s,true,2)",
            (agent, context),
        )
        _event(conn, agent, context, turn, 1, "turn_opened")
        _event(conn, agent, context, turn, 2, "reply")
    return agent, context, turn


async def test_preview_before_the_timestamp_migration(db_url: str) -> None:
    assert db_url
    with (
        throwaway_database("preview_idle_turn") as url,
        psycopg.connect(url, autocommit=True) as conn,
    ):
        _ = conn.execute(cast(LiteralString, SCHEMA_SQL.read_text(encoding="utf-8")))
        _ = conn.execute(
            "ALTER TABLE agent_runtime_events DROP COLUMN started_at, DROP COLUMN ended_at"
        )
        agent, context, turn = _seed(conn)
        _ = _seed(conn, status="running")
        plan = await preview(url)
        assert len(plan.turns) == 1
        row = plan.turns[0]
        assert (row.agent_id, row.epoch, row.context_id, row.turn_id) == (agent, 0, context, turn)
        assert (
            row.opened_seq,
            row.last_event_seq,
            row.last_event_ended_at,
            row.planned_ended_at,
        ) == (
            1,
            2,
            None,
            None,
        )
        assert conn.execute(
            "SELECT last_seq FROM agent_runtime_streams WHERE agent_id=%s", (agent,)
        ).fetchone() == (2,)


async def test_apply_rechecks_running_and_closes_only_the_reviewed_turns(
    db_conn: psycopg.Connection,
    db_url: str,
) -> None:
    timed, _, timed_turn = _seed(db_conn)
    untimed, _, untimed_turn = _seed(db_conn)
    raced, raced_context, raced_turn = _seed(db_conn)
    next_turn_agent, next_context, _ = _seed(db_conn)
    stamp = datetime(2026, 12, 4, 5, 0, 12, 123000, tzinfo=UTC)
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_runtime_events SET started_at=%s, ended_at=%s WHERE agent_id=%s AND seq=2",
            (stamp, stamp, timed),
        )
    plan = await preview(db_url)
    assert {row.agent_id for row in plan.turns} == {timed, untimed, raced, next_turn_agent}
    with db_conn.transaction():
        _ = db_conn.execute("UPDATE agents_meta SET status='running' WHERE id=%s", (raced,))
        _event(db_conn, next_turn_agent, next_context, uuid4(), 3, "turn_opened")
        _ = db_conn.execute(
            "UPDATE agent_runtime_streams SET last_seq=3 WHERE agent_id=%s", (next_turn_agent,)
        )
    await apply_plan(db_url, plan)
    await apply_plan(db_url, plan)
    assert db_conn.execute(
        "SELECT agent_id,turn_id,seq,started_at,ended_at FROM agent_runtime_events "
        "WHERE kind='turn_ended' ORDER BY agent_id"
    ).fetchall() == [(timed, timed_turn, 3, stamp, stamp), (untimed, untimed_turn, 3, None, None)]
    assert db_conn.execute(
        "SELECT status,runtime_owner FROM agents_meta WHERE id=%s", (raced,)
    ).fetchone() == ("running", None)
    assert db_conn.execute(
        "SELECT turn_id,context_id FROM agent_runtime_events WHERE agent_id=%s AND seq=1", (raced,)
    ).fetchone() == (raced_turn, raced_context)
