# meiva:note
# Remote rounds compose three independently safe shell reclamation paths: terminal owners first,
# then expired rows, then stale unexpired rows. These integration tests use the real database and
# runner wire stub to pin that ordering without duplicating expiry/stale-path edge cases.
from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from psycopg_pool import ConnectionPool

from base.api_contracts.agent_contract import ShellKillMode
from base.clock import Clock, ClockConfig
from base.clock.tests.fakes import system_clock
from base.clock.tests.manual_timers import ManualTimers
from base.daemon.loop_health import LoopProgress
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.db.scan import KeysetScan
from base.db.tests.identity_rows import create_agent
from base.events.live.bus import EventBus
from base.telemetry.tests.capture.event_capture import EmittedEvents
from base.telemetry.tests.capture.event_capture import emitted_events as emitted_events
from ops.rpc_schemas import ShellInfo, ShellKillResult, ShellProbeResult
from ops.tests.rpc_support import rpc_client
from services.upkeep.ttl_reaper.remote import remote_round
from services.upkeep.ttl_reaper.tests.runner_stub import Reply, completed, runner
from services.upkeep.ttl_reaper.tests.slices import database_now, reaper_config


# meiva:note
# The production reaper takes a synchronous pool, so the integration boundary
# uses a small real pool rather than an async test convenience wrapper.
@pytest.fixture()
def reaper_pool(db_url: str, *, database_gate: ProcessDbGate) -> Iterator[ConnectionPool]:
    """The reaper's bounded pool for this database-integrated module."""
    import base.db

    pool = base.db.pool(max_size=2, gate=database_gate)
    yield pool
    pool.close()


def _agent(conn: psycopg.Connection, *, status: str = "running") -> int:
    agent_id = create_agent(conn)
    conn.execute(
        "INSERT INTO agents_meta (id, spawner, status, machine) VALUES (%s, 'user', %s, 'main-mini')",
        (agent_id, status),
    )
    conn.commit()
    return agent_id


def _shell(
    conn: psycopg.Connection,
    agent_id: int,
    session_id: int,
    *,
    expires_at: datetime,
    created_at: datetime | None = None,
) -> None:
    conn.execute(
        "INSERT INTO agent_shell_ttls (agent_id, session_id, expires_at, created_at) "
        "VALUES (%s, %s, %s, %s)",
        (agent_id, session_id, expires_at, created_at or expires_at - timedelta(hours=1)),
    )
    conn.commit()


def _rows(conn: psycopg.Connection, agent_id: int) -> list[int]:
    return [
        row[0]
        for row in conn.execute(
            "SELECT session_id FROM agent_shell_ttls WHERE agent_id = %s ORDER BY session_id",
            (agent_id,),
        ).fetchall()
    ]


def _progress() -> LoopProgress:
    return LoopProgress("test", 60.0, clock=system_clock())


def _killed(*, interrupted: bool) -> dict[str, Any]:
    return ShellKillResult(mode=ShellKillMode.KILLED, interrupted=interrupted).model_dump(
        mode="json"
    )


def _probed(*session_ids: int) -> dict[str, Any]:
    return ShellProbeResult(
        shells=[ShellInfo(id=session_id) for session_id in session_ids]
    ).model_dump(mode="json")


async def test_remote_round_kills_the_expired_row_and_sweeps_the_dead_sessions_row(
    db_conn: psycopg.Connection,
    reaper_pool: ConnectionPool,
    event_bus: EventBus,
    *,
    database_gate: ProcessDbGate,
) -> None:
    agent_id = _agent(db_conn)
    _shell(db_conn, agent_id, 5, expires_at=datetime.now(UTC) - timedelta(minutes=1))
    _shell(
        db_conn,
        agent_id,
        6,
        expires_at=datetime.now(UTC) + timedelta(days=365),
        created_at=datetime.now(UTC) - timedelta(hours=1),
    )

    def answer(call: dict[str, Any]) -> Reply:
        return completed(_killed(interrupted=False) if call["kind"] == "shell_kill" else _probed())

    with runner(db_conn, "main-mini", answer) as wire:
        await remote_round(
            reaper_pool,
            Database.from_settings(gate=database_gate),
            event_bus,
            _progress(),
            reaper_config(),
            rpc_client()[0],
        )

    assert [call["kind"] for call in wire.calls] == ["shell_kill", "shell_probe"]
    assert _rows(db_conn, agent_id) == []


async def test_remote_round_without_its_sweep_leaves_the_rows_alone(
    db_conn: psycopg.Connection,
    reaper_pool: ConnectionPool,
    event_bus: EventBus,
    *,
    database_gate: ProcessDbGate,
) -> None:
    agent_id = _agent(db_conn)
    _shell(db_conn, agent_id, 1, expires_at=datetime.now(UTC) + timedelta(days=365))

    with runner(db_conn, "main-mini", lambda _call: completed(_probed())) as wire:
        await remote_round(
            reaper_pool,
            Database.from_settings(gate=database_gate),
            event_bus,
            _progress(),
            reaper_config(),
            rpc_client()[0],
            sweep=False,
        )

    assert wire.calls == []
    assert _rows(db_conn, agent_id) == [1]


async def test_healthy_active_shell_keeps_stale_backlog_at_zero_across_rounds(
    db_conn: psycopg.Connection,
    reaper_pool: ConnectionPool,
    event_bus: EventBus,
    emitted_events: EmittedEvents,
    *,
    database_gate: ProcessDbGate,
) -> None:
    agent_id = _agent(db_conn)
    now = database_now(db_conn)
    _shell(
        db_conn,
        agent_id,
        6,
        expires_at=now + timedelta(days=1),
        created_at=now - timedelta(minutes=15),
    )
    timers = ManualTimers(wall_start=now)
    config = reaper_config(
        clock=Clock(ClockConfig("UTC", "UTC", False), timers=timers, now=timers.now)
    )
    stale = KeysetScan[tuple[int, int]]()
    db = Database.from_settings(gate=database_gate)
    with runner(db_conn, "main-mini", lambda _call: completed(_probed(6))) as wire:
        for _ in range(3):
            await remote_round(
                reaper_pool, db, event_bus, _progress(), config, rpc_client()[0], stale=stale
            )
            timers.advance(60)

    assert [call["kind"] for call in wire.calls] == ["shell_probe"] * 3
    assert _rows(db_conn, agent_id) == [6]
    assert [
        (event.attributes["oldest_pending_age_seconds"], event.attributes["skipped"])
        for event in emitted_events.named("retryable_scan")
        if event.attributes["queue"] == "ttl-stale"
    ] == [(0, 0)] * 3


async def test_stale_backlog_counts_rows_only_after_missing_machine_grace(
    db_conn: psycopg.Connection,
    reaper_pool: ConnectionPool,
    event_bus: EventBus,
    emitted_events: EmittedEvents,
    *,
    database_gate: ProcessDbGate,
) -> None:
    agent_id = _agent(db_conn)
    now = database_now(db_conn)
    _shell(
        db_conn,
        agent_id,
        9,
        expires_at=now + timedelta(days=1),
        created_at=now - timedelta(minutes=30),
    )
    machine = "missing-shell-runner"
    _ = db_conn.execute("UPDATE agents_meta SET machine=%s WHERE id=%s", (machine, agent_id))
    _ = db_conn.execute(
        "INSERT INTO machine_probe (machine_name, online, last_probe_at) VALUES (%s, false, %s)",
        (machine, now - timedelta(minutes=1)),
    )
    _ = db_conn.execute("""
        CREATE FUNCTION defer_absent_shell_delete() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE check_violation USING MESSAGE = 'cleanup is still pending';
        END; $$;
        CREATE TRIGGER defer_absent_shell_delete BEFORE DELETE ON agent_shell_ttls
        FOR EACH ROW WHEN (OLD.session_id = 9) EXECUTE FUNCTION defer_absent_shell_delete();
        """)
    db_conn.commit()
    timers = ManualTimers(wall_start=now)
    config = reaper_config(
        clock=Clock(ClockConfig("UTC", "UTC", False), timers=timers, now=timers.now)
    )
    stale = KeysetScan[tuple[int, int]]()
    db = Database.from_settings(gate=database_gate)
    try:
        await remote_round(
            reaper_pool, db, event_bus, _progress(), config, rpc_client()[0], stale=stale
        )
        _ = db_conn.execute(
            "UPDATE machine_probe SET last_probe_at=%s WHERE machine_name=%s",
            (now - timedelta(minutes=12), machine),
        )
        db_conn.commit()
        timers.advance(60)
        await remote_round(
            reaper_pool, db, event_bus, _progress(), config, rpc_client()[0], stale=stale
        )

        assert _rows(db_conn, agent_id) == [9]
        first, second = [
            event.attributes
            for event in emitted_events.named("retryable_scan")
            if event.attributes["queue"] == "ttl-stale"
        ]
        assert (first["oldest_pending_age_seconds"], first["skipped"]) == (0, 0)
        assert (second["oldest_pending_age_seconds"], second["skipped"]) == (480, 1)
    finally:
        db_conn.rollback()
        _ = db_conn.execute("DROP TRIGGER defer_absent_shell_delete ON agent_shell_ttls")
        _ = db_conn.execute("DROP FUNCTION defer_absent_shell_delete()")
        db_conn.commit()
