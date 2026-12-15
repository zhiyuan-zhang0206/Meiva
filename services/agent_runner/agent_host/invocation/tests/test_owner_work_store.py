import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import UUID

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.owner_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    request_digest,
)
from base.agents.inbox.sqlite_store import (
    insert_inbound,
    install_inbox_schema,
    read_inbound_fact,
    read_inbound_facts,
)
from services.agent_runner.agent_host.invocation.owner_turn_store import (
    accept_steered_turn,
    ensure_turn_schema,
    read_work_steps,
    reserve_steered_turn,
    set_running,
    settle_turn,
    timeline_entries,
    write_work_step,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnFailure,
    OwnerTurnStatus,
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


def _seed_steered_and_interrupted_turns(
    conn: sqlite3.Connection, agent: UUID, operator: OriginPrincipal
) -> tuple[int, int, int, int]:
    step1 = TimelineItem(item_id="s1", kind="agent_reasoning", payload="Step 1")
    step2 = TimelineItem(item_id="s2", kind="agent_code", payload="Step 2")
    interrupted_step = TimelineItem(item_id="i1", kind="agent_code", payload="Before interrupt")
    install_inbox_schema(conn)
    ensure_turn_schema(conn)

    def add_fact(key: str, text: str) -> int:
        req = InboundRequest(agent, 0, operator, OperationKey(key), "chat", text)
        return insert_inbound(conn, req, generation=0, digest=request_digest(req)).inbox_id

    f73 = read_inbound_fact(conn, agent, add_fact("k73", "Turn 73"))
    f75 = read_inbound_fact(conn, agent, add_fact("k75", "Root 75"))
    f76 = read_inbound_fact(conn, agent, add_fact("k76", "Steered 76"))
    f77 = read_inbound_fact(conn, agent, add_fact("k77", "Steered 77"))
    assert f73 is not None and f75 is not None and f76 is not None and f77 is not None
    t73 = set_running(conn, f73, generation=0)
    assert write_work_step(conn, 0, t73.inbox_id, interrupted_step, ordinal=0)
    _ = settle_turn(
        conn,
        t73,
        t73.__class__(
            t73.inbox_id,
            t73.inbox_operation_id,
            t73.receipt_digest,
            t73.generation,
            OwnerTurnStatus.FAILED,
            None,
            None,
            OwnerTurnFailure.INTERRUPTED,
        ),
    )
    t75 = set_running(conn, f75, generation=0)
    t76 = set_running(conn, f76, generation=0)
    t77 = set_running(conn, f77, generation=0)
    reserve_steered_turn(conn, t75, t76)
    reserve_steered_turn(conn, t75, t77)
    accept_steered_turn(conn, t76)
    accept_steered_turn(conn, t77)
    assert write_work_step(conn, 0, t75.inbox_id, step1, ordinal=0)
    assert write_work_step(conn, 0, t75.inbox_id, step2, ordinal=1)
    return t73.inbox_id, t75.inbox_id, t76.inbox_id, t77.inbox_id


def test_timeline_entries_link_steered_cohorts_and_preserve_interrupted_work(
    tmp_path: Path,
) -> None:
    agent = UUID("0190a000-0000-7000-8000-000000000405")
    operator = OriginPrincipal("agent:0190a000-0000-7000-8000-000000000001")
    with closing(sqlite3.connect(tmp_path / "steered.db")) as conn:
        with conn:
            id73, id75, id76, id77 = _seed_steered_and_interrupted_turns(conn, agent, operator)
        with conn:
            _ = conn.execute("BEGIN")
            all_facts = read_inbound_facts(conn, agent, after_id=0, limit=10)
            entries = timeline_entries(conn, all_facts, 0, may_replay_work=False)
            tail_facts = read_inbound_facts(conn, agent, after_id=0, limit=2, descending=True)
            tail_entries = timeline_entries(conn, tail_facts, 0, may_replay_work=False)
        by_id = {entry.fact.receipt.inbox_id: entry for entry in entries}
        assert [item.item_id for item in by_id[id73].work_steps] == ["i1"]
        assert by_id[id75].foreground_inbox_id is None
        assert [item.item_id for item in by_id[id75].work_steps] == ["s1", "s2"]
        assert by_id[id76].foreground_inbox_id == id75
        assert by_id[id77].foreground_inbox_id == id75

        tail_by_id = {entry.fact.receipt.inbox_id: entry for entry in tail_entries}
        assert [item.item_id for item in tail_by_id[id76].work_steps] == ["s1", "s2"]
        assert tail_by_id[id77].work_steps == ()
