from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.checkpoint.serde.types import TASKS, _DeltaSnapshot

from agent.runtime.native.sqlite_checkpoint import (
    CheckpointBlobRow,
    CheckpointRow,
    CheckpointWriteRow,
    InvalidNativeCheckpointError,
    import_native_checkpoints,
    read_native_checkpoint,
    verify_native_checkpoint_inventory,
)
from base.agents.history.checkpoint_serializer import CheckpointSerializer
from base.db.sqlite.write import MIN_SQLITE_VERSION, read_transaction, write_transaction
from base.host.boundary.untyped import object_mapping

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires the platform SQLite writer"
)

_THREAD = "42"
_DELTA = '{"counters_since_delta_snapshot":{"messages":[1,0]}}'


def _checkpoint(
    identity: str,
    parent: str | None = None,
    *,
    namespace: str = "",
    v: int = 4,
    metadata: str = "{}",
    versions: dict[str, str | int] | None = None,
) -> CheckpointRow:
    return CheckpointRow(
        _THREAD,
        namespace,
        identity,
        parent,
        None,
        json.dumps(
            {
                "v": v,
                "id": identity,
                "ts": "2026-12-13T00:00:00+00:00",
                "channel_versions": versions or {},
                "versions_seen": {},
                "channel_values": {"inline": "preserved"}
                if versions and "inline" in versions
                else {},
            }
        ),
        metadata,
    )


def _blob(channel: str, version: str, value: object) -> CheckpointBlobRow:
    tag, blob = CheckpointSerializer(allowed_msgpack_modules=None).dumps_typed(value)
    return CheckpointBlobRow(_THREAD, "", channel, version, tag, blob)


def _write(
    checkpoint_id: str, task: str, path: str, index: int, channel: str, value: object
) -> CheckpointWriteRow:
    tag, blob = CheckpointSerializer(allowed_msgpack_modules=None).dumps_typed(value)
    return CheckpointWriteRow(_THREAD, "", checkpoint_id, task, path, index, channel, tag, blob)


def test_import_reopen_and_read_exact_delta_fork(tmp_path: Path) -> None:
    path = tmp_path / "agent.db"
    seed = SystemMessage(content="start", id="seed")
    first = HumanMessage(content="first", id="first")
    second = HumanMessage(content="second", id="second")
    pending = HumanMessage(content="only pending on target", id="pending")
    delta = '{"counters_since_delta_snapshot":{"messages":[1,0]},"compact_boundary":true}'
    rows = [
        _checkpoint("01", versions={"messages": "1", "tombstone": 1, "inline": "1"}),
        _checkpoint("02", "01", metadata=delta, versions={"messages": "2"}),
        _checkpoint("03", "02", metadata=delta, versions={"messages": "3"}),
        _checkpoint("04", "01", metadata=delta, versions={"messages": "4"}),
        _checkpoint("01", namespace="nested"),
    ]
    blobs = [
        _blob("messages", "1", _DeltaSnapshot([seed])),
        CheckpointBlobRow(_THREAD, "", "tombstone", "1", "empty", None),
    ]
    writes = [
        _write("02", "a", "z", 0, "messages", [second]),
        _write("02", "z", "a", 0, "messages", [first]),
        _write("03", "target", "", -1, "messages", [pending]),
    ]
    with write_transaction(path, darwin=False, timeout_s=1) as conn:
        _ = conn.execute("CREATE TABLE platform_note (value TEXT)")
        _ = conn.execute("INSERT INTO platform_note VALUES ('same outer commit')")
        import_native_checkpoints(
            conn, thread_id=_THREAD, checkpoints=rows, blobs=blobs, writes=writes
        )
        import_native_checkpoints(
            conn, thread_id=_THREAD, checkpoints=rows, blobs=blobs, writes=writes
        )

    with write_transaction(path, darwin=False, timeout_s=1) as conn:
        _ = conn.execute("PRAGMA query_only=ON")
        exact = read_native_checkpoint(conn, thread_id=_THREAD, checkpoint_id="03")
        head = read_native_checkpoint(conn, thread_id=_THREAD)
        root = read_native_checkpoint(conn, thread_id=_THREAD, checkpoint_id="01")
        nested = read_native_checkpoint(conn, thread_id=_THREAD, checkpoint_ns="nested")
        assert exact is not None and head is not None and root is not None and nested is not None
        assert exact.checkpoint["channel_values"]["messages"] == [seed, first, second]
        assert exact.parent_config is not None
        assert object_mapping(exact.parent_config.get("configurable", {}))["checkpoint_id"] == "02"
        assert exact.pending_writes == [("target", "messages", [pending])]
        assert head.checkpoint["channel_values"]["messages"] == [seed]
        assert head.checkpoint["id"] == "04"
        assert root.checkpoint["channel_values"] == {"messages": [seed], "inline": "preserved"}
        assert nested.checkpoint["channel_values"] == {}
        assert conn.execute("SELECT value FROM platform_note").fetchone() == ("same outer commit",)
        assert read_native_checkpoint(conn, thread_id=_THREAD, checkpoint_id="missing") is None


def test_legacy_pending_sends_use_parent_task_path_order(tmp_path: Path) -> None:
    with write_transaction(tmp_path / "agent.db", darwin=False, timeout_s=1) as conn:
        import_native_checkpoints(
            conn,
            thread_id=_THREAD,
            checkpoints=[
                _checkpoint("01", v=3, versions={"inline": "1"}),
                _checkpoint("02", "01", v=3, versions={"inline": "1"}),
            ],
            blobs=[],
            writes=[
                _write("01", "a", "z", 1, TASKS, "later"),
                _write("01", "z", "a", 0, TASKS, "first"),
            ],
        )
        checkpoint = read_native_checkpoint(conn, thread_id=_THREAD)
        assert checkpoint is not None
        assert checkpoint.checkpoint["channel_values"][TASKS] == ["first", "later"]


@pytest.mark.parametrize(
    ("rows", "writes", "expected"),
    [
        ([_checkpoint("02", "01", metadata='{"compact_boundary":true}')], [], "missing parent"),
        ([_checkpoint("02", "02")], [], "missing parent"),
        ([_checkpoint("01")], [_write("02", "task", "", 0, "messages", [])], "missing checkpoint"),
        ([_checkpoint("01", versions={"messages": "1"})], [], "required blob"),
        (
            [
                _checkpoint(
                    "01",
                    metadata='{"counters_since_delta_snapshot":{"messages":[1,0]}}',
                    versions={"messages": "1"},
                )
            ],
            [],
            "messages history is missing",
        ),
    ],
)
def test_invalid_import_rolls_back_even_if_caller_catches(
    tmp_path: Path, rows: list[CheckpointRow], writes: list[CheckpointWriteRow], expected: str
) -> None:
    with write_transaction(tmp_path / "agent.db", darwin=False, timeout_s=1) as conn:
        _ = conn.execute("CREATE TABLE platform_note (value TEXT)")
        _ = conn.execute("INSERT INTO platform_note VALUES ('before savepoint')")
        with pytest.raises(InvalidNativeCheckpointError, match=expected) as failed:
            import_native_checkpoints(
                conn, thread_id=_THREAD, checkpoints=rows, blobs=[], writes=writes
            )
        assert failed.value.key[0] == _THREAD
        assert (
            conn.execute(
                "SELECT name FROM sqlite_schema WHERE name LIKE 'native_checkpoint%'"
            ).fetchall()
            == []
        )
        assert conn.execute("SELECT value FROM platform_note").fetchone() == ("before savepoint",)


def test_conflicting_replay_preserves_original_checkpoint(tmp_path: Path) -> None:
    with write_transaction(tmp_path / "agent.db", darwin=False, timeout_s=1) as conn:
        row = _checkpoint("01", metadata='{"precise":1234567890.12345678901234567890}')
        import_native_checkpoints(conn, thread_id=_THREAD, checkpoints=[row], blobs=[], writes=[])
        with pytest.raises(InvalidNativeCheckpointError, match="differ"):
            import_native_checkpoints(
                conn,
                thread_id=_THREAD,
                checkpoints=[row._replace(metadata="{}")],
                blobs=[],
                writes=[],
            )
        assert conn.execute("SELECT metadata FROM native_checkpoints").fetchone() == (row.metadata,)


def test_release_denied_aborts_outer_commit(tmp_path: Path) -> None:
    path = tmp_path / "agent.db"
    with write_transaction(path, darwin=False, timeout_s=1) as conn:
        _ = conn.execute("CREATE TABLE platform_note (value TEXT)")
        _ = conn.execute("INSERT INTO platform_note VALUES ('already committed')")

    def refuse_release(
        action: int,
        operation: str | None,
        name: str | None,
        _database: str | None,
        _source: str | None,
    ) -> int:
        if (
            action == sqlite3.SQLITE_SAVEPOINT
            and operation == "RELEASE"
            and name == "native_checkpoint_import"
        ):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with (
        pytest.raises(sqlite3.ProgrammingError, match="closed"),
        write_transaction(path, darwin=False, timeout_s=1) as conn,
    ):
        _ = conn.execute("INSERT INTO platform_note VALUES ('uncommitted')")
        conn.set_authorizer(refuse_release)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            import_native_checkpoints(
                conn, thread_id=_THREAD, checkpoints=[_checkpoint("01")], blobs=[], writes=[]
            )

    with write_transaction(path, darwin=False, timeout_s=1) as conn:
        assert conn.execute("SELECT value FROM platform_note").fetchall() == [
            ("already committed",)
        ]
        assert (
            conn.execute(
                "SELECT name FROM sqlite_schema WHERE name = 'native_checkpoints'"
            ).fetchall()
            == []
        )


def test_new_snapshot_cannot_mask_unrecoverable_ancestor(tmp_path: Path) -> None:
    rows = [
        _checkpoint("01", metadata=_DELTA, versions={"messages": "1"}),
        _checkpoint("02", "01", versions={"messages": "2"}),
    ]
    blobs = [_blob("messages", "2", _DeltaSnapshot([SystemMessage(content="fresh snapshot")]))]
    with write_transaction(tmp_path / "agent.db", darwin=False, timeout_s=1) as conn:
        with pytest.raises(
            InvalidNativeCheckpointError, match="messages history is missing"
        ) as failed:
            import_native_checkpoints(
                conn, thread_id=_THREAD, checkpoints=rows, blobs=blobs, writes=[]
            )
        assert failed.value.key == (_THREAD, "", "01")
        assert (
            conn.execute(
                "SELECT name FROM sqlite_schema WHERE name = 'native_checkpoints'"
            ).fetchall()
            == []
        )


def test_import_visits_each_checkpoint_once_on_chain_and_fork(tmp_path: Path) -> None:
    chain_size = 32
    rows = [_checkpoint("00", versions={"messages": "0"})]
    rows.extend(
        _checkpoint(
            f"{index:02}", f"{index - 1:02}", metadata=_DELTA, versions={"messages": str(index)}
        )
        for index in range(1, chain_size)
    )
    rows.append(_checkpoint("99", "16", metadata=_DELTA, versions={"messages": "99"}))
    seed = SystemMessage(content="seed", id="seed")
    added = HumanMessage(content="ancestor write", id="ancestor")
    statements: list[str] = []

    with write_transaction(tmp_path / "agent.db", darwin=False, timeout_s=1) as conn:
        conn.set_trace_callback(statements.append)
        import_native_checkpoints(
            conn,
            thread_id=_THREAD,
            checkpoints=rows[::-1],
            blobs=[_blob("messages", "0", _DeltaSnapshot([seed]))],
            writes=[_write("04", "a", "a", 0, "messages", [added])],
        )
        conn.set_trace_callback(None)
        lookups = [
            sql
            for sql in statements
            if sql.startswith("SELECT thread_id, checkpoint_ns, checkpoint_id, ")
            and " FROM native_checkpoints WHERE " in sql
            and "AND checkpoint_id =" in sql
        ]
        assert len(lookups) == len(rows)
        for checkpoint_id in ("16", "31", "99"):
            checkpoint = read_native_checkpoint(
                conn, thread_id=_THREAD, checkpoint_id=checkpoint_id
            )
            assert checkpoint is not None
            assert checkpoint.checkpoint["channel_values"]["messages"] == [seed, added]


@pytest.mark.parametrize(
    ("mutation", "table", "key", "detail"),
    [
        (None, None, (), ""),
        (
            "DELETE FROM native_checkpoints",
            "checkpoints",
            (_THREAD, "", "01"),
            "missing stored row",
        ),
        (
            "INSERT INTO native_checkpoint_blobs (thread_id, checkpoint_ns, channel, version, type, blob) "
            "VALUES ('42', '', 'messages', 'extra', 'empty', NULL)",
            "checkpoint_blobs",
            (_THREAD, "", "messages", "extra"),
            "unexpected stored row",
        ),
        (
            "UPDATE native_checkpoint_writes SET thread_id = '43'",
            "checkpoint_writes",
            ("43", "", "01", "task", -1),
            "different thread",
        ),
        (
            """UPDATE native_checkpoints SET metadata = '{ "step": 1 }'""",
            "checkpoints",
            (_THREAD, "", "01"),
            "differs from frozen cut",
        ),
    ],
)
def test_verify_frozen_inventory_after_reopen(
    tmp_path: Path, mutation: str | None, table: str | None, key: tuple[object, ...], detail: str
) -> None:
    path = tmp_path / "agent.db"
    rows = [_checkpoint("01", metadata='{"step":1}', versions={"messages": "1"})]
    blobs = [_blob("messages", "1", _DeltaSnapshot([]))]
    writes = [_write("01", "task", "", -1, "messages", [])]
    with write_transaction(path, darwin=False, timeout_s=1) as conn:
        import_native_checkpoints(
            conn, thread_id=_THREAD, checkpoints=rows, blobs=blobs, writes=writes
        )
        if mutation is not None:
            _ = conn.execute(mutation)

    with read_transaction(path, timeout_s=1) as conn:
        if table is None:
            verify_native_checkpoint_inventory(
                conn, thread_id=_THREAD, checkpoints=rows, blobs=blobs, writes=writes
            )
            return
        with pytest.raises(InvalidNativeCheckpointError, match=detail) as failed:
            verify_native_checkpoint_inventory(
                conn, thread_id=_THREAD, checkpoints=rows, blobs=blobs, writes=writes
            )
        assert (failed.value.table, failed.value.key) == (table, key)
