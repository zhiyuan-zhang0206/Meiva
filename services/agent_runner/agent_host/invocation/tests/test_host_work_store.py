import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import (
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
from services.agent_runner.agent_host.invocation.host_turn_facts import (
    record_turn_output,
    start_turn_timing,
)
from services.agent_runner.agent_host.invocation.host_turn_store import (
    accept_steered_turn,
    ensure_turn_schema,
    finish_steered_group,
    read_turn,
    read_work_steps,
    reserve_steered_turn,
    set_running,
    settle_turn,
    timeline_entries,
    write_work_step,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnFailure,
    HostTurnFailureCause,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.settlement.recovery import interrupted

_NOW = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)


def test_host_work_steps_are_scoped_ordered_and_durable(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    first = TimelineItem(item_id="call", kind="agent_code", payload="query", activity_pending=True)
    finished = first.model_copy(update={"activity_pending": None})
    second = TimelineItem(item_id="result", kind="code_output", payload="error")
    with closing(sqlite3.connect(database)) as conn:
        assert read_work_steps(conn, 5, [11]) == {}
        with conn:
            _ = conn.execute("CREATE TABLE host_turns (inbox_id INTEGER PRIMARY KEY)")
            _ = conn.execute("INSERT INTO host_turns (inbox_id) VALUES (11), (12)")
            assert write_work_step(conn, 5, 11, first, now=_NOW)
            assert write_work_step(conn, 5, 11, second, now=_NOW)
            assert not write_work_step(conn, 5, 11, first, now=_NOW)
            assert write_work_step(conn, 5, 11, finished, now=_NOW)
            assert not write_work_step(conn, 5, 11, finished, now=_NOW)
            assert write_work_step(conn, 6, 11, first, now=_NOW)
            assert write_work_step(conn, 5, 12, first, now=_NOW)
    with closing(sqlite3.connect(database)) as conn:
        assert read_work_steps(conn, 5, [11]) == {11: (finished, second)}
        assert read_work_steps(conn, 5, [11, 12]) == {11: (finished, second), 12: (first,)}
        assert read_work_steps(conn, 6, [11, 12]) == {11: (first,)}
        assert read_work_steps(conn, 5, [21]) == {}


def test_host_work_steps_sort_by_ordinal_and_migrate_legacy_table(tmp_path: Path) -> None:
    database = tmp_path / "legacy.db"
    thought = TimelineItem(item_id="thought", kind="agent_reasoning", payload="Plan")
    tool = TimelineItem(item_id="tool", kind="agent_code", payload="ls", activity_pending=True)
    tool_done = tool.model_copy(update={"activity_pending": None})
    with closing(sqlite3.connect(database)) as conn:
        with conn:
            _ = conn.execute("CREATE TABLE host_turns (inbox_id INTEGER PRIMARY KEY)")
            _ = conn.execute("INSERT INTO host_turns (inbox_id) VALUES (1)")
            _ = conn.execute("""
                CREATE TABLE host_turn_work_items (
                    inbox_id INTEGER NOT NULL REFERENCES host_turns(inbox_id),
                    generation INTEGER NOT NULL,
                    item_id TEXT NOT NULL,
                    item_json TEXT NOT NULL,
                    UNIQUE (generation, inbox_id, item_id)
                ) STRICT
            """)
            _ = conn.execute(
                "INSERT INTO host_turn_work_items VALUES (1, 0, ?, ?)",
                (tool.item_id, tool.model_dump_json(exclude_none=True)),
            )
        assert read_work_steps(conn, 0, [1]) == {1: (tool,)}
        with conn:
            _ = conn.execute("BEGIN")
            assert write_work_step(conn, 0, 1, tool_done, now=_NOW, ordinal=1)
            assert write_work_step(conn, 0, 1, thought, now=_NOW, ordinal=0)
            assert write_work_step(
                conn,
                0,
                1,
                tool_done.model_copy(update={"payload": "ls -la"}),
                now=_NOW,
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
    assert write_work_step(conn, 0, t73.inbox_id, interrupted_step, now=_NOW, ordinal=0)
    _ = settle_turn(
        conn,
        t73,
        t73.__class__(
            t73.inbox_id,
            t73.inbox_operation_id,
            t73.receipt_digest,
            t73.generation,
            HostTurnStatus.FAILED,
            None,
            None,
            HostTurnFailure.INTERRUPTED,
        ),
    )
    t75 = set_running(conn, f75, generation=0)
    t76 = set_running(conn, f76, generation=0)
    t77 = set_running(conn, f77, generation=0)
    reserve_steered_turn(conn, t75, t76)
    reserve_steered_turn(conn, t75, t77)
    accept_steered_turn(conn, t76)
    accept_steered_turn(conn, t77)
    assert write_work_step(conn, 0, t75.inbox_id, step1, now=_NOW, ordinal=0)
    assert write_work_step(conn, 0, t75.inbox_id, step2, now=_NOW, ordinal=1)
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


def test_a_timing_table_from_before_output_times_gains_them_and_old_rows_read_unknown(
    tmp_path: Path,
) -> None:
    later = _NOW.replace(minute=5)
    with closing(sqlite3.connect(tmp_path / "agent.db")) as conn:
        with conn:
            _ = conn.execute("CREATE TABLE host_turns (inbox_id INTEGER PRIMARY KEY)")
            _ = conn.execute("INSERT INTO host_turns (inbox_id) VALUES (1), (2)")
            _ = conn.execute("""
                CREATE TABLE host_turn_timing (
                    inbox_id INTEGER PRIMARY KEY REFERENCES host_turns(inbox_id),
                    started_at TEXT NOT NULL,
                    ended_at TEXT
                ) STRICT
            """)
            _ = conn.execute(
                "INSERT INTO host_turn_timing VALUES (1, '2026-12-17T00:00:00+00:00', NULL)"
            )
            start_turn_timing(conn, 2, _NOW)
            step = TimelineItem(item_id="s", kind="agent_code", payload="ls")
            assert write_work_step(conn, 0, 2, step, now=_NOW)
            assert not write_work_step(conn, 0, 2, step, now=later)
            record_turn_output(conn, 2, later)
        rows = conn.execute(
            "SELECT inbox_id, first_output_at, last_output_at FROM host_turn_timing ORDER BY 1"
        ).fetchall()
    assert rows == [(1, None, None), (2, _NOW.isoformat(), later.isoformat())]


def test_a_steered_input_interrupted_with_its_foreground_keeps_the_same_cause(
    tmp_path: Path,
) -> None:
    agent = UUID("0190a000-0000-7000-8000-000000000002")
    operator = OriginPrincipal("agent:0190a000-0000-7000-8000-000000000001")
    with closing(sqlite3.connect(tmp_path / "steered.db")) as conn:
        with conn:
            _, id75, id76, id77 = _seed_steered_and_interrupted_turns(conn, agent, operator)
            root = read_turn(conn, id75)
            assert root is not None
            settled = finish_steered_group(
                conn, root, interrupted(root, HostTurnFailureCause.HOST_STOP), settle_turn
            )
        causes = [read_turn(conn, inbox) for inbox in (id75, id76, id77)]
    assert settled.failure_cause is HostTurnFailureCause.HOST_STOP
    assert [(turn.failure_reason, turn.failure_cause) for turn in causes if turn] == [
        (HostTurnFailure.INTERRUPTED, HostTurnFailureCause.HOST_STOP)
    ] * 3
