import sqlite3
from contextlib import closing
from pathlib import Path

from base.agents.history.timeline_item import TimelineItem
from services.agent_runner.agent_host.invocation.owner_turn_store import (
    read_work_steps,
    write_work_step,
)


def test_owner_work_steps_are_scoped_ordered_and_durable(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    first = TimelineItem(item_id="call", kind="agent_code", payload="query", activity_pending=True)
    finished = first.model_copy(update={"activity_pending": None})
    second = TimelineItem(item_id="result", kind="code_output", payload="error")
    with closing(sqlite3.connect(database)) as conn:
        assert read_work_steps(conn, 5, [11]) == {}
        with conn:
            _ = conn.execute("CREATE TABLE owner_turns (inbox_id INTEGER PRIMARY KEY)")
            _ = conn.execute("INSERT INTO owner_turns (inbox_id) VALUES (11), (12)")
            assert write_work_step(conn, 5, 11, first)
            assert write_work_step(conn, 5, 11, second)
            assert not write_work_step(conn, 5, 11, first)
            assert write_work_step(conn, 5, 11, finished)
            assert not write_work_step(conn, 5, 11, finished)
            assert write_work_step(conn, 6, 11, first)
            assert write_work_step(conn, 5, 12, first)
    with closing(sqlite3.connect(database)) as conn:
        assert read_work_steps(conn, 5, [11]) == {11: (finished, second)}
        assert read_work_steps(conn, 5, [11, 12]) == {11: (finished, second), 12: (first,)}
        assert read_work_steps(conn, 6, [11, 12]) == {11: (first,)}
        assert read_work_steps(conn, 5, [21]) == {}
