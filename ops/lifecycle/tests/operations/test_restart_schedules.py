from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg_pool import AsyncConnectionPool, ConnectionPool

from base.agents.incarnation.lifecycle_commands import TRIGGER_AFTER_KILL_COMMAND
from base.agents.messages.kwargs import NoteTag
from base.agents.recovery.breaker import (
    HALT_REASON_TURN_STALLED,
    admit_pending_wake,
    record_harness_halt,
)
from base.db import Database
from base.events.live.bus import EventBus
from base.lm.catalog import ModelCatalog
from ops import lifecycle
from ops.lifecycle.tests.loopback.agent_host import ServedAgentHost
from ops.rpc_schemas import RestartAgentRequest, ResurrectAgentRequest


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
    agent_host: ServedAgentHost,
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
        host=agent_host.host,
        catalog=model_catalog,
        default_model="deepseek-flash",
        home=unit_home,
        environ={},
    )

    assert _state(db_conn, sid) == before
    assert db_conn.execute(
        "SELECT kind, status FROM inbound_messages WHERE agent_id=%s "
        "AND kind IN ('restart', 'terminate') ORDER BY id",
        (owner,),
    ).fetchall() == [("terminate", "done")]
    assert db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id=%s AND source='system:schedules'",
        (owner,),
    ).fetchone() == (0,)
    if overlay is not None:
        assert db_conn.execute(
            "SELECT config_overlay->>'llm_model' FROM agents_meta WHERE id=%s", (owner,)
        ).fetchone() == (overlay["llm_model"],)


@pytest.mark.parametrize("source", ["force", "user", "reaper"])
def test_real_death_after_an_old_restart_cancels_and_leaves_owner_notice(
    db_conn: psycopg.Connection,
    db_pool: ConnectionPool,
    lifecycle_agent_id: int,
    source: str,
) -> None:
    owner = lifecycle_agent_id
    cancelled = [_schedule(db_conn, owner), _schedule(db_conn, owner, suffix="-second")]
    kept = _schedule(db_conn, owner, "keep")
    before = _state(db_conn, kept)
    lifecycle.force_terminate_transaction(owner, db_pool, source="user", preserve_shells=True)
    assert all(_state(db_conn, sid)[0:2] == (True, "scheduled") for sid in cancelled)
    db_conn.execute(
        "UPDATE agents_meta SET status='idling', termination_source=NULL WHERE id=%s", (owner,)
    )
    db_conn.commit()
    if source == "force":
        lifecycle.force_terminate_transaction(owner, db_pool, source="user")
    else:
        db_conn.execute(
            "UPDATE agents_meta SET status='terminated', termination_source=%s WHERE id=%s",
            (source, owner),
        )
        db_conn.commit()
    assert all(_state(db_conn, sid) == (False, "cancelled", None) for sid in cancelled)
    assert _state(db_conn, kept) == before
    notes = db_conn.execute(
        "SELECT agent_id, content, kind, status, payload FROM inbound_messages "
        "WHERE source='system:schedules' ORDER BY id"
    ).fetchall()
    assert len(notes) == 1
    assert notes[0][0] == owner
    assert notes[0][2:] == (
        "system_note",
        "pending",
        {"note_tag": NoteTag.LIFECYCLE_TERMINATE.value, "passive": True},
    )
    for sid in cancelled:
        assert f"- #{sid}: owned-cancel" in notes[0][1]
    assert f"#{kept}:" not in notes[0][1]
    # meiva:note
    # Resurrection leaves the passive notice available without recancelling.
    db_conn.execute(
        "UPDATE agents_meta SET status='idling', termination_source=NULL WHERE id=%s", (owner,)
    )
    db_conn.commit()
    assert db_conn.execute(
        "SELECT status FROM inbound_messages WHERE agent_id=%s AND source='system:schedules'",
        (owner,),
    ).fetchall() == [("pending",)]


def test_pending_restart_cannot_exempt_a_true_force_termination(
    db_conn: psycopg.Connection,
    db_pool: ConnectionPool,
    lifecycle_agent_id: int,
) -> None:
    owner = lifecycle_agent_id
    sid = _schedule(db_conn, owner)
    db_conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source) "
        "VALUES (%s, '', 'restart', 'user')",
        (owner,),
    )
    db_conn.commit()
    lifecycle.force_terminate_transaction(owner, db_pool, source="user")
    assert _state(db_conn, sid) == (False, "cancelled", None)
    assert db_conn.execute(
        "SELECT status, payload->'lifecycle_result'->>'outcome' FROM inbound_messages "
        "WHERE agent_id=%s AND kind='restart'",
        (owner,),
    ).fetchone() == ("done", "superseded")


def test_preserving_restart_fences_older_pending_chat(
    db_conn: psycopg.Connection,
    db_pool: ConnectionPool,
    lifecycle_agent_id: int,
) -> None:
    owner = lifecycle_agent_id
    sid = _schedule(db_conn, owner)
    db_conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source) "
        "VALUES (%s, 'old chat', 'chat', 'agent:1')",
        (owner,),
    )
    db_conn.commit()
    lifecycle.force_terminate_transaction(owner, db_pool, source="user", preserve_shells=True)
    assert _state(db_conn, sid)[0:2] == (True, "scheduled")
    eligible = db_conn.execute(
        sql.SQL(
            "SELECT count(*) FROM inbound_messages m JOIN agents_meta "
            "ON agents_meta.id=m.agent_id WHERE m.agent_id=%s AND m.kind='chat' "
            "AND m.status='pending' AND ({fence})"
        ).format(fence=sql.SQL(TRIGGER_AFTER_KILL_COMMAND)),
        (owner,),
    ).fetchone()
    assert eligible == (0,)


def test_release_setting_does_not_leak_and_works_inside_savepoint(
    db_conn: psycopg.Connection,
    db_pool: ConnectionPool,
    lifecycle_agent_id: int,
) -> None:
    owner = lifecycle_agent_id
    sid = _schedule(db_conn, owner)
    lifecycle.force_terminate_transaction(owner, db_pool, source="user", preserve_shells=True)
    with db_pool.connection() as conn:
        assert conn.execute(
            "SELECT COALESCE(current_setting('meiva.lifecycle_release', true), '')"
        ).fetchone() == ("",)
    db_conn.execute(
        "UPDATE agents_meta SET status='idling', termination_source=NULL WHERE id=%s",
        (owner,),
    )
    db_conn.commit()
    with db_conn.transaction():
        db_conn.execute("SELECT set_config('meiva.lifecycle_release', 'restart', true)")
        with db_conn.transaction():
            db_conn.execute(
                "UPDATE agents_meta SET status='terminated', termination_source='user' WHERE id=%s",
                (owner,),
            )
    assert _state(db_conn, sid)[0:2] == (True, "scheduled")
    db_conn.execute(
        "UPDATE agents_meta SET status='idling', termination_source=NULL WHERE id=%s",
        (owner,),
    )
    db_conn.execute(
        "UPDATE agents_meta SET status='terminated', termination_source='user' WHERE id=%s",
        (owner,),
    )
    db_conn.commit()
    assert _state(db_conn, sid) == (False, "cancelled", None)


@pytest.mark.parametrize(
    ("operation", "source", "recovered"),
    [
        ("restart", "user", True),
        ("restart", "agent:42", True),
        ("restart", "external_agent:codex", True),
        ("restart", "agent:<self>", False),
        ("restart", "watcher:1", False),
        ("restart", "shell:1", False),
        ("restart", "schedule:1", False),
        ("restart", "system", False),
        ("restart", "system:restart", False),
        ("restart", "system:maintenance", False),
        ("restart", "self", False),
        ("resurrect", "user", True),
        ("resurrect", "agent:42", True),
        ("resurrect", "external_agent:codex", True),
        ("resurrect", "agent:<self>", False),
        ("resurrect", "watcher:1", False),
        ("resurrect", "shell:1", False),
        ("resurrect", "schedule:1", False),
        ("resurrect", "system", False),
        ("resurrect", "system:restart", False),
        ("resurrect", "system:maintenance", False),
    ],
)
async def test_idling_halt_recovery_requires_operator_intent(
    db_conn: psycopg.Connection,
    db_pool: ConnectionPool,
    aops_pool: AsyncConnectionPool,
    lifecycle_agent_id: int,
    database: Database,
    event_bus: EventBus,
    model_catalog: ModelCatalog,
    agent_host: ServedAgentHost,
    unit_home: Path,
    operation: str,
    source: str,
    recovered: bool,
) -> None:
    aid = lifecycle_agent_id
    actual_source = f"agent:{aid}" if source == "agent:<self>" else source
    _ = db_conn.execute("UPDATE agents_meta SET harness='antigravity' WHERE id=%s", (aid,))
    _ = db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source) "
        "VALUES(%s,'queued before halt','chat','user')",
        (aid,),
    )
    db_conn.commit()
    async with aops_pool.connection() as conn:
        await record_harness_halt(conn, aid, HALT_REASON_TURN_STALLED)
    assert not await admit_pending_wake(aops_pool, aid)
    if operation == "restart":
        restart = await lifecycle.restart_agent_op(
            database,
            event_bus,
            aid,
            RestartAgentRequest(source=actual_source, message="restart"),
            db_pool,
            host=agent_host.host,
            catalog=model_catalog,
            default_model="deepseek-flash",
            home=unit_home,
            environ={},
        )
        assert restart.status == "enqueued"
    else:
        resurrect = await lifecycle.resurrect_agent_op(
            database, event_bus, aid, ResurrectAgentRequest(resurrected_by=actual_source)
        )
        assert resurrect.status == ("spawned" if recovered else "already_alive")

    row = db_conn.execute(
        "SELECT status, permanent_reject_streak, last_permanent_reject_reason, "
        "recovery_halted_at IS NULL, wake_suppressed_until, wake_suppress_reason "
        "FROM agents_meta WHERE id=%s",
        (aid,),
    ).fetchone()
    assert row == (
        ("idling", 0, None, True, None, None)
        if recovered
        else ("idling", 1, HALT_REASON_TURN_STALLED, False, None, None)
    )
    assert await admit_pending_wake(aops_pool, aid) is recovered
    assert db_conn.execute(
        "SELECT status FROM inbound_messages WHERE agent_id=%s AND content='queued before halt'",
        (aid,),
    ).fetchone() == ("pending",)
    if operation == "resurrect":
        assert db_conn.execute(
            "SELECT count(*) FROM inbound_messages WHERE agent_id=%s AND kind='resurrect'",
            (aid,),
        ).fetchone() == (0,)


async def test_idling_halt_resurrect_with_prompt_skips_resurrect_marker(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    lifecycle_agent_id: int,
    database: Database,
    event_bus: EventBus,
) -> None:
    aid = lifecycle_agent_id
    async with aops_pool.connection() as conn:
        await record_harness_halt(conn, aid, HALT_REASON_TURN_STALLED)
    resurrect = await lifecycle.resurrect_agent_op(
        database,
        event_bus,
        aid,
        ResurrectAgentRequest(resurrected_by="user", prompt="retry after top-up"),
    )
    assert resurrect.status == "spawned"
    rows = db_conn.execute(
        "SELECT kind, source, content, status FROM inbound_messages WHERE agent_id=%s ORDER BY id",
        (aid,),
    ).fetchall()
    assert rows == [("chat", "user", "retry after top-up", "pending")]
    assert await admit_pending_wake(aops_pool, aid) is True
