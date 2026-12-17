from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from services.agent_runner.agent_host.invocation.host_schedules.legacy_import import (
    BACKUP_SUFFIX,
    PendingImport,
    import_legacy_schedules,
    pending_import,
    read_import_failures,
)
from services.agent_runner.agent_host.invocation.host_schedules.store import read_schedules

_OWNER = UUID("01936f7e-0000-7000-8000-000000000001")
_TARGET = UUID("0190a000-0000-7000-8000-00000000f002")
_NOW = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
_NEXT = "2026-12-18T12:00:00Z"

# The legacy shape this import reads; the modules that created it are deleted with it.
_LEGACY = (
    "CREATE TABLE host_schedule_definitions (schedule_id INTEGER PRIMARY KEY, "
    "definition_json TEXT NOT NULL)",
    "CREATE TABLE host_schedule_read_entries (schedule_id INTEGER PRIMARY KEY, payload TEXT)",
    "CREATE TABLE schedule_occurrences (schedule_id TEXT, nominal_fire_at TEXT, state TEXT, "
    "host_generation INTEGER)",
)
_EXTERNAL = (
    "CREATE TABLE external_schedules (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, "
    "description TEXT, trigger_kind TEXT, target_agent_uuid TEXT, creator_agent_uuid TEXT, "
    "message TEXT, run_at TEXT, cron_expr TEXT, interval_seconds INTEGER, timezone TEXT, "
    "timeout_seconds INTEGER, next_launch_at TEXT, enabled INTEGER, status TEXT, "
    "last_error TEXT, created_at TEXT, updated_at TEXT)"
)


def _definition(schedule_id: int, *, wake: bool, script: str = "print('x')") -> str:
    body: dict[str, object] = {
        "schedule_id": schedule_id,
        "trigger_kind": "cron",
        "script": script,
        "timeout_seconds": 600,
        "next_launch_at": _NEXT,
        "enabled": True,
        "run_at": None,
        "cron_expr": "0 4 * * *",
        "interval_seconds": None,
        "timezone": "Asia/Shanghai",
        "secret_env_vars": [],
    }
    if wake:
        body["wake"] = {"agent": str(_TARGET), "content": "good morning"}
    return json.dumps(body)


def _legacy_db(path: Path, rows: list[tuple[int, str, str]], *, external: bool = False) -> None:
    with closing(sqlite3.connect(path)) as conn:
        for statement in _LEGACY:
            _ = conn.execute(statement)
        if external:
            _ = conn.execute(_EXTERNAL)
        for schedule_id, name, definition in rows:
            _ = conn.execute(
                "INSERT INTO host_schedule_definitions VALUES (?, ?)", (schedule_id, definition)
            )
            meta = {"id": schedule_id, "name": name, "created_at": "2026-01-01T00:00:00Z"}
            _ = conn.execute(
                "INSERT INTO host_schedule_read_entries VALUES (?, ?)",
                (schedule_id, json.dumps(meta)),
            )
        conn.commit()


def _tables(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as conn:
        rows: list[tuple[str]] = conn.execute("SELECT name FROM sqlite_schema").fetchall()
    return {name for (name,) in rows}


_GUARD_SCRIPT = "print('guard')"


def _import_every_store(tmp_path: Path) -> tuple[Path, Path, Path]:
    host_db = tmp_path / "host.db"
    _legacy_db(
        host_db,
        [
            (10, "morning", _definition(10, wake=True)),
            (11, "guard", _definition(11, wake=False, script=_GUARD_SCRIPT)),
            (12, "probe", _definition(12, wake=False, script="print('probe')")),
            (52, "meiva_usage:codex-user", _definition(52, wake=False)),
        ],
        external=True,
    )
    with closing(sqlite3.connect(host_db)) as conn:
        _ = conn.execute(
            "INSERT INTO external_schedules (name, trigger_kind, target_agent_uuid, "
            "creator_agent_uuid, message, interval_seconds, timezone, timeout_seconds, "
            "next_launch_at, enabled, status, created_at, updated_at) VALUES ('ext', 'every', ?, "
            "?, 'hi', 60, 'UTC', 60, ?, 1, 'scheduled', ?, ?)",
            (str(_TARGET), str(_OWNER), _NEXT, _NEXT, _NEXT),
        )
        conn.commit()
    agent_db = tmp_path / "agent.db"
    _legacy_db(agent_db, [(3, "reminder", _definition(3, wake=True))])
    empty_db = tmp_path / "empty.db"
    _legacy_db(empty_db, [])
    workspace = tmp_path / "legacy-workspace"
    workspace.mkdir()
    _ = (workspace / "state.json").write_text("{}")

    assert pending_import(host_db) == PendingImport(first=True, failed=frozenset())
    import_legacy_schedules(
        host_db,
        "mini",
        [(_OWNER, agent_db), (UUID(int=5), empty_db)],
        legacy_workspace=workspace,
        work_root=tmp_path / "node-schedules",
        darwin=False,
        now=_NOW,
    )
    assert pending_import(host_db) is None
    return host_db, agent_db, empty_db


def test_node_schedules_keep_their_ids_and_external_rows_get_fresh_ones(tmp_path: Path) -> None:
    host_db, _agent_db, _empty_db = _import_every_store(tmp_path)

    with closing(sqlite3.connect(host_db)) as conn:
        node = {row.id: row for row in read_schedules(conn)}
    assert set(node) == {10, 11, 12, 13}
    assert (node[10].action, node[10].message) == ("message", "good morning")
    assert node[10].created_by == "machine-schedule:mini"
    assert (node[11].script_text, node[11].script_ref) == (_GUARD_SCRIPT, None)
    assert node[12].script_text == "print('probe')"
    assert (node[13].name, node[13].created_by) == ("ext", f"agent:{_OWNER}")
    assert None not in {row.next_fire_at for row in node.values()}
    assert (tmp_path / "node-schedules" / "11" / "state.json").is_file()


def test_agent_schedules_are_imported_into_their_own_database(tmp_path: Path) -> None:
    _host_db, agent_db, _empty_db = _import_every_store(tmp_path)

    with closing(sqlite3.connect(agent_db)) as conn:
        [reminder] = read_schedules(conn)
    assert (reminder.id, reminder.created_by) == (3, f"agent:{_OWNER}")
    assert reminder.trigger.timezone == "Asia/Shanghai"


def test_each_imported_database_keeps_a_backup_and_loses_its_legacy_tables(
    tmp_path: Path,
) -> None:
    host_db, agent_db, empty_db = _import_every_store(tmp_path)

    for database in (host_db, agent_db):
        assert "host_schedule_definitions" not in _tables(database)
        backup = database.with_name(database.name + BACKUP_SUFFIX)
        assert "host_schedule_definitions" in _tables(backup)
    assert "external_schedules" not in _tables(host_db)
    assert not empty_db.with_name(empty_db.name + BACKUP_SUFFIX).exists()


def _import(host_db: Path, agents: list[tuple[UUID, Path]], tmp_path: Path) -> None:
    import_legacy_schedules(
        host_db,
        "mini",
        agents,
        legacy_workspace=None,
        work_root=tmp_path / "node-schedules",
        darwin=False,
        now=_NOW,
    )


def test_an_agent_database_that_cannot_be_imported_is_left_as_it_was_and_recorded(
    tmp_path: Path,
) -> None:
    host_db = tmp_path / "host.db"
    _legacy_db(host_db, [])
    agent_db = tmp_path / "agent.db"
    _legacy_db(agent_db, [(3, "script", _definition(3, wake=False))])

    _import(host_db, [(_OWNER, agent_db)], tmp_path)

    assert "host_schedule_definitions" in _tables(agent_db)
    assert "schedules" not in _tables(agent_db)
    assert read_import_failures(host_db) == ((_OWNER, "an agent schedule only delivers a message"),)
    assert pending_import(host_db) == PendingImport(first=False, failed=frozenset({_OWNER}))


def test_a_repaired_agent_database_is_imported_on_the_next_start(tmp_path: Path) -> None:
    host_db = tmp_path / "host.db"
    _legacy_db(host_db, [])
    agent_db = tmp_path / "agent.db"
    _legacy_db(agent_db, [(3, "script", _definition(3, wake=False))])
    _import(host_db, [(_OWNER, agent_db)], tmp_path)
    still_broken = tmp_path / "other.db"
    _legacy_db(still_broken, [(4, "script", _definition(4, wake=False))])
    other = UUID(int=9)
    _import(host_db, [(other, still_broken)], tmp_path)

    # The operator repairs the database: the script row becomes a message.
    with closing(sqlite3.connect(agent_db)) as conn:
        _ = conn.execute(
            "UPDATE host_schedule_definitions SET definition_json = ?",
            (_definition(3, wake=True),),
        )
        conn.commit()
    _import(host_db, [(_OWNER, agent_db), (other, still_broken)], tmp_path)

    with closing(sqlite3.connect(agent_db)) as conn:
        assert [row.id for row in read_schedules(conn)] == [3]
    assert [agent for agent, _ in read_import_failures(host_db)] == [other]
