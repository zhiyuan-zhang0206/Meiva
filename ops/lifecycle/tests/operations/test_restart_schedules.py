from pathlib import Path

import psycopg
import pytest
from psycopg_pool import ConnectionPool

from base.agents.incarnation.restart_transition import RestartTransition, restart_transition_of
from base.db import Database
from base.events.live.bus import EventBus
from base.lm.catalog import ModelCatalog
from ops import lifecycle
from ops.rpc_schemas import RestartAgentRequest


def _schedule(
    conn: psycopg.Connection, owner: int, policy: str = "cancel", suffix: str = ""
) -> int:
    row = conn.execute(
        "INSERT INTO schedules (name, script, command, machine, owner_agent_id, "
        "trigger_kind, interval_seconds, enabled, status, next_launch_at, on_owner_terminate) "
        "SELECT %s, 'pass', 'python run.py', machine, id, 'every', 60, true, "
        "'scheduled', now() + interval '1 hour', %s FROM agents_meta WHERE id=%s RETURNING id",
        (f"owned-{policy}{suffix}", policy, owner),
    ).fetchone()
    assert row is not None
    conn.commit()
    return row[0]


def _state(conn: psycopg.Connection, sid: int) -> tuple[object, ...]:
    row = conn.execute(
        "SELECT enabled, status, next_launch_at FROM schedules WHERE id=%s", (sid,)
    ).fetchone()
    conn.commit()
    assert row is not None
    return row


@pytest.mark.parametrize(
    "overlay", [None, {"llm_model": "gpt-6.1-sol", "reasoning_effort": "medium"}]
)
async def test_external_restart_preserves_schedules(
    db_conn: psycopg.Connection,
    db_pool: ConnectionPool,
    lifecycle_agent_id: int,
    database: Database,
    event_bus: EventBus,
    model_catalog: ModelCatalog,
    unit_home: Path,
    overlay: dict[str, object] | None,
) -> None:
    owner = lifecycle_agent_id
    db_conn.execute("UPDATE agents_meta SET harness='codex' WHERE id=%s", (owner,))
    db_conn.commit()
    sid = _schedule(db_conn, owner)
    before = _state(db_conn, sid)

    await lifecycle.restart_agent_op(
        database,
        event_bus,
        owner,
        RestartAgentRequest(source="user", message="restart", config_overlay=overlay),
        db_pool,
        catalog=model_catalog,
        default_model="deepseek-flash",
        home=unit_home,
    )

    assert _state(db_conn, sid) == before
    assert db_conn.execute(
        "SELECT kind, status FROM inbound_messages WHERE agent_id=%s "
        "AND kind IN ('restart', 'terminate') ORDER BY id",
        (owner,),
    ).fetchall() == [("restart", "pending")]
    assert db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id=%s AND source='system:schedules'",
        (owner,),
    ).fetchone() == (0,)
    if overlay is not None:
        row = db_conn.execute(
            "SELECT payload FROM inbound_messages WHERE agent_id=%s AND kind='restart'", (owner,)
        ).fetchone()
        assert row is not None
        assert restart_transition_of(row[0]) == RestartTransition("codex", overlay)
