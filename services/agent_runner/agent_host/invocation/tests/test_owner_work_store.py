import sqlite3
from contextlib import closing
from pathlib import Path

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
