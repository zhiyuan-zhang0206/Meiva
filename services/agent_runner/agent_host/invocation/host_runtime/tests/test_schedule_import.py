"""A host that last ran the previous release imports its schedules on first start."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from base.cluster.authority.peer_contract.tests.signing import AGENT
from base.db.sqlite.write import read_transaction
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.schedule_engine import (
    HostScheduleDatabases,
    HostScheduleSink,
    import_legacy_if_due,
)
from services.agent_runner.agent_host.invocation.host_runtime.tests.host_fixture import (
    fixture_host,
)
from services.agent_runner.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    ScriptLaunch,
)

_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
_DEFINITION: dict[str, object] = {
    "schedule_id": 7,
    "trigger_kind": "every",
    "script": "",
    "timeout_seconds": 60,
    "next_launch_at": "2026-12-15T11:00:00Z",
    "enabled": True,
    "run_at": None,
    "cron_expr": None,
    "interval_seconds": 3600,
    "timezone": "UTC",
    "secret_env_vars": [],
    "wake": {"agent": str(AGENT), "content": "good morning"},
}


def _write_legacy_host_db(path: Path) -> None:
    with closing(sqlite3.connect(path)) as conn:
        _ = conn.execute(
            "CREATE TABLE host_schedule_definitions (schedule_id INTEGER PRIMARY KEY, "
            "definition_json TEXT NOT NULL)"
        )
        _ = conn.execute(
            "CREATE TABLE host_schedule_read_entries (schedule_id INTEGER PRIMARY KEY, "
            "payload TEXT)"
        )
        _ = conn.execute(
            "INSERT INTO host_schedule_definitions VALUES (7, ?)", (json.dumps(_DEFINITION),)
        )
        _ = conn.execute(
            "INSERT INTO host_schedule_read_entries VALUES (7, ?)",
            (json.dumps({"id": 7, "name": "morning"}),),
        )
        conn.commit()


def test_a_legacy_host_db_is_imported_and_the_engine_delivers_a_node_message(
    tmp_path: Path,
) -> None:
    state = tmp_path / "agents"
    state.mkdir()
    writes = fixture_host(state)
    _write_legacy_host_db(writes.node.node_database)

    import_legacy_if_due(writes, home=tmp_path, legacy_workspace=None, now=_NOW)
    engine = HostScheduleEngine(
        HostScheduleDatabases(writes, lambda: (AGENT,)),
        HostScheduleSink(writes, None),
        ScriptLaunch(Path("python"), tmp_path, {}, tmp_path / "work"),
        lambda: _NOW,
    )
    engine.recover()
    _ = engine.tick()

    rows, _running = engine.snapshot(None)
    assert [(row.id, row.name, row.last_error) for row in rows] == [(7, "morning", None)]
    with read_transaction(state / str(AGENT) / "agent.db", timeout_s=2) as conn:
        assert object_of(conn.execute("SELECT principal, content FROM host_inbox").fetchall) == [
            ("machine-schedule:mini", "good morning")
        ]
