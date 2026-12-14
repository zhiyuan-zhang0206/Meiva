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


def test_owner_work_steps_sort_by_ordinal_and_migrate_legacy_table(tmp_path: Path) -> None:
    database = tmp_path / "legacy.db"
    thought = TimelineItem(item_id="thought", kind="agent_reasoning", payload="Plan")
    tool = TimelineItem(item_id="tool", kind="agent_code", payload="ls", activity_pending=True)
    tool_done = tool.model_copy(update={"activity_pending": None})
    with closing(sqlite3.connect(database)) as conn:
        with conn:
            _ = conn.execute("CREATE TABLE owner_turns (inbox_id INTEGER PRIMARY KEY)")
            _ = conn.execute("INSERT INTO owner_turns (inbox_id) VALUES (1)")
            _ = conn.execute("""
                CREATE TABLE owner_turn_work_items (
                    inbox_id INTEGER NOT NULL REFERENCES owner_turns(inbox_id),
                    generation INTEGER NOT NULL,
                    item_id TEXT NOT NULL,
                    item_json TEXT NOT NULL,
                    UNIQUE (generation, inbox_id, item_id)
                ) STRICT
            """)
            _ = conn.execute(
                "INSERT INTO owner_turn_work_items VALUES (1, 0, ?, ?)",
                (tool.item_id, tool.model_dump_json(exclude_none=True)),
            )
        assert read_work_steps(conn, 0, [1]) == {1: (tool,)}
        with conn:
            _ = conn.execute("BEGIN")
            assert write_work_step(conn, 0, 1, tool_done, ordinal=1)
            assert write_work_step(conn, 0, 1, thought, ordinal=0)
            assert write_work_step(
                conn,
                0,
                1,
                tool_done.model_copy(update={"payload": "ls -la"}),
                ordinal=99,
            )
        assert [item.item_id for item in read_work_steps(conn, 0, [1])[1]] == ["thought", "tool"]
