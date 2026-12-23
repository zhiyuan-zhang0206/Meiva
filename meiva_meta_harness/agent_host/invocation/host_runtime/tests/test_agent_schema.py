import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.db.sqlite.schema import SchemaVersionError
from base.host.boundary.untyped import object_sequence
from base.host.env.harness.owned_tree import OwnedTree
from meiva_meta_harness.agent_host.invocation.directory_activity import read_last_activity
from meiva_meta_harness.agent_host.invocation.harness_process_store import read_harness_process
from meiva_meta_harness.agent_host.invocation.host_local import (
    bridge_home,
    client_owned_home,
    record_free_home,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_5 import (
    downgrade_to_version_5,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_6 import (
    downgrade_to_version_6,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_8 import (
    downgrade_to_version_8,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_9 import (
    downgrade_to_version_9,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_10 import (
    downgrade_to_version_10,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_11 import (
    downgrade_to_version_11,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    read_delivery_batches,
    record_delivery_batch,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

from .host_fixture import fixture_host, submit_chat

_TABLES = frozenset(
    [
        "timeline_items",
        "timeline_meta",
        "host_agent_steps",
        "host_authority",
        "host_chat_attachments",
        "host_bridge_home",
        "host_bridge_status",
        "host_client_inbox_ack",
        "host_delivery_batch",
        "host_delivery_interrupt_result",
        "host_harness_process",
        "host_inbox",
        "host_llm_usage_ledger",
        "host_open_turn",
        "host_projected_turn_inputs",
        "host_projected_turns",
        "host_question_operations",
        "host_questions",
        "host_record_free_client",
        "host_stopped_input",
        "publication_read_state",
        "schedules",
        "user_agent_label",
        "user_chat_visibility",
    ]
)
_INDEXES = frozenset(
    [
        "idx_timeline_items_active",
        "idx_timeline_items_note_type",
        "idx_timeline_items_parent",
        "idx_timeline_items_rev",
        "idx_timeline_items_turn_seq",
        "idx_host_projected_turns_activity",
        "idx_host_inbox_delivery_id",
        "idx_host_llm_usage_ledger_occurred_at",
    ]
)


def _objects(conn: sqlite3.Connection) -> set[object]:
    rows = conn.execute(
        "SELECT type, name FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"
    ).fetchall()
    return set(object_sequence(rows))


def test_activation_installs_exact_schema_and_operations_run_without_ddl(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path.resolve())
    database = writes.node.agent_state_dir / str(AGENT) / "agent.db"
    expected = {("table", name) for name in _TABLES} | {("index", name) for name in _INDEXES}
    with AGENT_DB.read(database, timeout_s=0) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (AGENT_DB.version,)
        assert _objects(conn) == expected
        assert read_last_activity(conn) is None

    first = submit_chat(writes, "first")
    second = submit_chat(writes, "second")
    members = (first, second)
    key = combined_input_key(AGENT, members)
    now = datetime(2026, 12, 20, tzinfo=UTC)
    statements: list[str] = []
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        conn.set_trace_callback(statements.append)
        record_delivery_batch(conn, key, members, agent=AGENT, created_at=now.isoformat())
        assert read_delivery_batches(conn) == {key: members}
    assert not any(
        sql.lstrip().upper().startswith(("CREATE", "ALTER", "DROP")) for sql in statements
    )

    writes.activate(AGENT)
    with AGENT_DB.read(database, timeout_s=0) as conn:
        assert _objects(conn) == expected
        assert read_delivery_batches(conn) == {key: members}


@pytest.mark.parametrize("kind", ("ordinary", "attached", "record_free"))
def test_client_ownership_is_selected_by_rows(tmp_path: Path, kind: str) -> None:
    writes = fixture_host(tmp_path.resolve())
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        if kind == "attached":
            _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")
        if kind == "record_free":
            _ = conn.execute("INSERT INTO host_record_free_client VALUES (1)")

    writes.activate(AGENT)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert bridge_home(conn) is (kind == "attached")
        assert record_free_home(conn) == (kind == "record_free")
        assert client_owned_home(conn) == (kind != "ordinary")


def test_activation_and_local_opens_reject_an_unstamped_database(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path.resolve())
    database = writes.node.agent_state_dir / str(AGENT) / "agent.db"
    with closing(sqlite3.connect(database)) as conn:
        _ = conn.execute("PRAGMA user_version = 0")
    with pytest.raises(SchemaVersionError, match="version 0, expected 12"):
        writes.activate(AGENT)
    for write in (False, True):
        with (
            pytest.raises(SchemaVersionError, match="version 0, expected 12"),
            writes.local_turn_transaction(AGENT, write=write),
        ):
            pytest.fail("An unstamped database reached the caller")


@pytest.mark.parametrize(
    "downgrade",
    [
        downgrade_to_version_5,
        downgrade_to_version_6,
        downgrade_to_version_8,
        downgrade_to_version_9,
        downgrade_to_version_10,
        downgrade_to_version_11,
    ],
)
def test_an_earlier_database_migrates_to_the_fresh_schema(
    tmp_path: Path, downgrade: Callable[[Path], None]
) -> None:
    writes = fixture_host(tmp_path.resolve())
    database = writes.node.agent_state_dir / str(AGENT) / "agent.db"
    with AGENT_DB.read(database, timeout_s=0) as conn:
        fresh = _objects(conn)
        columns = conn.execute("PRAGMA table_info(host_open_turn)").fetchall()
    downgrade(database)

    assert AGENT_DB.migrate_existing(database, darwin=False, timeout_s=0)
    with AGENT_DB.read(database, timeout_s=0) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (12,)
        assert _objects(conn) == fresh
        assert conn.execute("PRAGMA table_info(host_open_turn)").fetchall() == columns


def test_migration_keeps_the_recorded_harness_process(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path.resolve())
    database = writes.node.agent_state_dir / str(AGENT) / "agent.db"
    downgrade_to_version_10(database)
    assert AGENT_DB.migrate_existing(database, darwin=False, timeout_s=0)
    with AGENT_DB.read(database, timeout_s=0) as conn:
        assert read_harness_process(conn) == OwnedTree(4242, 4242, 1.5)


def test_migration_names_record_items_by_their_place_in_the_record(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path.resolve())
    database = writes.node.agent_state_dir / str(AGENT) / "agent.db"
    b = f"br:{'a' * 32}"
    downgrade_to_version_8(database)
    with closing(sqlite3.connect(database)) as conn, conn:
        for name, parent in (
            (f"{b}:1:main:agy:0:h0.0.0", None),
            (f"{b}:turn-a:h5.0.0", f"{b}:1:main:agy:0:h0.0.0"),
            (f"{b}:turn-b:h5.0.0", None),
            (f"{b}:turn-c:call_1", None),
        ):
            _ = conn.execute(
                "INSERT INTO timeline_items (rev, item_id, parent_item_id, kind, status, "
                "show_timestamp, payload, body_state, meta_json) "
                "VALUES (1, ?, ?, 'tool_call', 'completed', 1, '', 'available', '{}')",
                (name, parent),
            )

    assert AGENT_DB.migrate_existing(database, darwin=False, timeout_s=0)
    with AGENT_DB.read(database, timeout_s=0) as conn:
        rows = conn.execute("SELECT item_id, parent_item_id FROM timeline_items ORDER BY seq")
        assert [tuple(row) for row in rows] == [
            (f"{b}:h0.0.0", None),
            # A second row of one record item keeps its name; the newest takes the short one.
            (f"{b}:turn-a:h5.0.0", f"{b}:h0.0.0"),
            (f"{b}:h5.0.0", None),
            (f"{b}:turn-c:call_1", None),
        ]
