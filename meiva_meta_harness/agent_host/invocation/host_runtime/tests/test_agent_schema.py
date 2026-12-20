import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.db.sqlite.schema import SchemaVersionError
from base.host.boundary.untyped import object_sequence
from meiva_meta_harness.agent_host.invocation.directory_activity import (
    read_directory_activity,
    record_directory_activity,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    ClientBinding,
    client_owned_home,
    read_client_binding,
    record_free_home,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    read_delivery_batches,
    record_delivery_batch,
)
from meiva_meta_harness.cluster.authority.peer_contract.tests.ids import AGENT
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

from .host_fixture import fixture_host, submit_chat

_TABLES = frozenset(
    [
        "agent_message_outbox",
        "agent_publications",
        "agent_timeline_row",
        "host_agent_steps",
        "host_authority",
        "host_chat_attachments",
        "host_client_admission",
        "host_client_binding",
        "host_client_inbox_ack",
        "host_delivery_batch",
        "host_delivery_interrupt_result",
        "host_directory_activity",
        "host_harness_process",
        "host_inbox",
        "host_inbox_receipts",
        "host_inbox_received",
        "host_llm_usage_ledger",
        "host_prior_chat_messages",
        "host_projected_turn_inputs",
        "host_projected_turns",
        "host_projected_work_steps",
        "host_projection_gaps",
        "host_question_operations",
        "host_questions",
        "host_record_free_client",
        "publication_read_state",
        "schedules",
        "user_agent_label",
        "user_chat_visibility",
    ]
)
_INDEXES = frozenset(
    [
        "agent_message_outbox_pending",
        "idx_agent_timeline_row_inbox",
        "idx_agent_timeline_row_publication",
        "idx_agent_timeline_row_publication_seq",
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
        assert read_directory_activity(conn) is None

    first = submit_chat(writes, "first")
    second = submit_chat(writes, "second")
    members = (first, second)
    key = combined_input_key(members)
    now = datetime(2026, 12, 20, tzinfo=UTC)
    statements: list[str] = []
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        conn.set_trace_callback(statements.append)
        record_directory_activity(conn, now)
        record_delivery_batch(conn, key, members, created_at=now.isoformat())
        assert read_delivery_batches(conn) == {key: members}
        assert read_directory_activity(conn) == (1, now)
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
    binding = ClientBinding("a" * 32, b"v" * 32, "cascade", tmp_path / "record.jsonl")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        if kind == "attached":
            _ = conn.execute(
                "INSERT INTO host_client_binding VALUES (1, ?, ?, ?, ?)",
                (
                    binding.binding_id,
                    binding.verifier,
                    binding.cascade_id,
                    str(binding.record_path),
                ),
            )
        if kind == "record_free":
            _ = conn.execute("INSERT INTO host_record_free_client VALUES (1)")

    writes.activate(AGENT)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert read_client_binding(conn) == (binding if kind == "attached" else None)
        assert record_free_home(conn) == (kind == "record_free")
        assert client_owned_home(conn) == (kind != "ordinary")


def test_activation_and_local_opens_reject_an_unstamped_database(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path.resolve())
    database = writes.node.agent_state_dir / str(AGENT) / "agent.db"
    with closing(sqlite3.connect(database)) as conn:
        _ = conn.execute("PRAGMA user_version = 0")
    with pytest.raises(SchemaVersionError, match="version 0, expected 2"):
        writes.activate(AGENT)
    for write in (False, True):
        with (
            pytest.raises(SchemaVersionError, match="version 0, expected 2"),
            writes.local_turn_transaction(AGENT, write=write),
        ):
            pytest.fail("An unstamped database reached the caller")
