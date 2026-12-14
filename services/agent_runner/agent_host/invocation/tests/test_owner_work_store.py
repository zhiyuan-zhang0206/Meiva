import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from services.agent_runner.agent_host.invocation.owner_turn_store import (
    read_work_steps,
    write_work_step,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerWorkStep


def test_owner_work_steps_are_scoped_ordered_and_durable(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    first = OwnerWorkStep(id="1", name="Search", status="running")
    finished = OwnerWorkStep(id="1", name="Search", status="completed")
    second = OwnerWorkStep(id="2", name="Run command", status="failed")
    with closing(sqlite3.connect(database)) as conn:
        assert read_work_steps(conn, 5, [11]) == {}
        with conn:
            _ = conn.execute("CREATE TABLE owner_turns (inbox_id INTEGER PRIMARY KEY)")
            _ = conn.execute("INSERT INTO owner_turns (inbox_id) VALUES (11), (12)")
            assert write_work_step(conn, 5, 11, second)
            assert write_work_step(conn, 5, 11, first)
            assert not write_work_step(conn, 5, 11, first)
            assert write_work_step(conn, 5, 11, finished)
            assert not write_work_step(conn, 5, 11, first)
            assert write_work_step(conn, 6, 11, first)
            assert write_work_step(conn, 5, 12, first)
    with closing(sqlite3.connect(database)) as conn:
        assert read_work_steps(conn, 5, [11]) == {11: (finished, second)}
        assert read_work_steps(conn, 5, [11, 12]) == {11: (finished, second), 12: (first,)}
        assert read_work_steps(conn, 6, [11, 12]) == {11: (first,)}
        assert read_work_steps(conn, 5, [21]) == {}


_LEGACY_WORK_TABLE = """
CREATE TABLE owner_turn_work_steps (
    inbox_id INTEGER NOT NULL REFERENCES owner_turns(inbox_id),
    generation INTEGER NOT NULL CHECK (generation >= 0),
    ordinal INTEGER NOT NULL CHECK (ordinal BETWEEN 1 AND 64),
    name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
    PRIMARY KEY (generation, inbox_id, ordinal)
) STRICT, WITHOUT ROWID
"""


def _seed_legacy_steps(conn: sqlite3.Connection) -> None:
    _ = conn.execute("PRAGMA foreign_keys=ON")
    with conn:
        _ = conn.execute("CREATE TABLE owner_turns (inbox_id INTEGER PRIMARY KEY)")
        _ = conn.execute(_LEGACY_WORK_TABLE)
        _ = conn.execute("CREATE INDEX work_name ON owner_turn_work_steps(name)")
        _ = conn.execute("CREATE TABLE insert_log (ordinal INTEGER)")
        _ = conn.execute("""
            CREATE TRIGGER log_work AFTER INSERT ON owner_turn_work_steps
            BEGIN INSERT INTO insert_log VALUES (NEW.ordinal); END
            """)
        _ = conn.execute("INSERT INTO owner_turns VALUES (11), (12)")
        _ = conn.execute(
            "INSERT INTO owner_turn_work_steps VALUES (11, 5, 64, 'Search', 'completed')"
        )
        _ = conn.execute("INSERT INTO owner_turn_work_steps VALUES (12, 6, 1, 'Search', 'failed')")


def test_owner_work_upgrade_preserves_the_legacy_table_records_and_schema_objects(
    tmp_path: Path,
) -> None:
    database = tmp_path / "agent.db"
    with closing(sqlite3.connect(database)) as conn:
        _seed_legacy_steps(conn)
        with conn:
            _ = conn.execute("BEGIN")
            assert write_work_step(
                conn, 5, 11, OwnerWorkStep(id="63", name="Search", status="running")
            )
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                _ = conn.execute(
                    "INSERT INTO owner_turn_work_steps VALUES (11, 5, 65, 'Search', 'running')"
                )
            for ordinal in range(65, 130):
                assert write_work_step(
                    conn, 5, 11, OwnerWorkStep(id=str(ordinal), name="Search", status="running")
                )
            assert write_work_step(
                conn, 5, 11, OwnerWorkStep(id="129", name="Search", status="completed")
            )
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                _ = conn.execute(
                    "INSERT INTO owner_turn_work_steps VALUES (11, 5, 0, 'Search', 'running')"
                )
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                _ = conn.execute(
                    "INSERT INTO owner_turn_work_steps VALUES (13, 5, 130, 'Search', 'running')"
                )
    with closing(sqlite3.connect(database)) as conn:
        assert [step.id for step in read_work_steps(conn, 5, [11])[11]] == [
            str(i) for i in range(63, 130)
        ]
        assert read_work_steps(conn, 5, [11])[11][-1].status == "completed"
        assert read_work_steps(conn, 6, [12])[12][0].status == "failed"
        assert conn.execute("SELECT count(*) FROM insert_log").fetchone() == (68,)
        assert conn.execute(
            "SELECT name FROM sqlite_schema WHERE type='index' AND name='work_name'"
        ).fetchone() == ("work_name",)


def test_failed_work_upgrade_restores_old_schema_even_if_caller_keeps_the_transaction(
    tmp_path: Path,
) -> None:
    with closing(sqlite3.connect(tmp_path / "agent.db")) as conn:
        _seed_legacy_steps(conn)
        with conn:
            _ = conn.execute("BEGIN")
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                _ = write_work_step(
                    conn, 5, 99, OwnerWorkStep(id="65", name="Search", status="running")
                )
            assert conn.in_transaction
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                _ = conn.execute(
                    "INSERT INTO owner_turn_work_steps VALUES (11, 5, 65, 'Search', 'running')"
                )
            assert (
                conn.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table' AND name='owner_turn_work_steps_new'"
                ).fetchone()
                is None
            )
            assert read_work_steps(conn, 5, [11])[11] == (
                OwnerWorkStep(id="64", name="Search", status="completed"),
            )
            assert write_work_step(
                conn, 5, 11, OwnerWorkStep(id="65", name="Search", status="running")
            )
        assert [step.id for step in read_work_steps(conn, 5, [11])[11]] == ["64", "65"]
