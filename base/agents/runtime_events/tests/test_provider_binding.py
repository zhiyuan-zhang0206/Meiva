import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from uuid import UUID

import pytest

from base.agents.history.runtime_locators import RecordBodyBatch, anchor_digest, source_key
from base.agents.runtime_events.provider_binding import (
    BindingConflictError,
    UnsupportedHarnessError,
    ensure_binding_schema,
    import_record_binding,
    list_record_binding_ids,
    read_record_binding,
    verify_record_binding,
)
from base.db.sqlite.write import MIN_SQLITE_VERSION, write_transaction
from base.lm.harness.claude.transcript.output_evidence import LocatorMiss, read_record_span
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.session.transcript.record_file import extend_jsonl_anchor

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires the platform SQLite writer"
)

WORKSPACE = Path("/synthetic/workspace")
SESSION = "2a38010f-0000-4000-8000-000000000001"
BINDING = UUID("0198c1a0-0000-7000-8000-000000000001")
START = "11" * 32
ROWS = [
    {
        "uuid": f"row-{i}",
        "type": "assistant",
        "sessionId": SESSION,
        "timestamp": f"2026-12-12T08:00:0{i}.000Z",
        "message": {
            "id": f"msg-{i}",
            "role": "assistant",
            "content": [{"type": "text", "text": f"text {i}"}],
            "stop_reason": "end_turn",
        },
    }
    for i in range(4)
]


def _lines() -> list[bytes]:
    return [json.dumps(row).encode() + b"\n" for row in ROWS]


def _record(home: Path, lines: list[bytes]) -> Path:
    path = project_record_path(home, WORKSPACE, SESSION)
    path.parent.mkdir(parents=True)
    _ = path.write_bytes(b"".join(lines))
    return path


def _batch(
    lines: list[bytes],
    *,
    first: int = 1,
    last: int = 3,
    harness: str = "claude_code",
    block: int = 0,
    reverse: bool = False,
) -> RecordBodyBatch:
    starts = [sum(len(line) for line in lines[:i]) for i in range(len(lines))]
    floor = starts[first]
    sealed_end = starts[last] + len(lines[last])
    anchor = extend_jsonl_anchor(START, b"".join(lines[first : last + 1]))
    return RecordBodyBatch.model_validate(
        {
            "wire_version": 1,
            "agent_id": 7,
            "epoch": 1,
            "harness": harness,
            "session_id": SESSION,
            "binding_id": BINDING,
            "binding_revision": 3,
            "placement_revision": 2,
            "record_revision": "rev-1",
            "floor": floor,
            "sealed_end": sealed_end,
            "seal_anchor": anchor,
            "locators": [
                {
                    "seq": str(i + 1),
                    "source_key": source_key(7, "record", str(i), "row"),
                    "start": starts[i],
                    "end": starts[i] + len(lines[i]),
                    "block": block,
                    "anchor": anchor_digest(ROWS[i]),
                }
                for i in (reversed if reverse else iter)(range(first, last + 1))
            ],
        }
    )


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    with write_transaction(tmp_path / "agent.db", darwin=False, timeout_s=1) as connection:
        ensure_binding_schema(connection)
        yield connection


def test_import_round_trips_identity_and_replays(conn: sqlite3.Connection) -> None:
    batch = _batch(_lines())
    assert import_record_binding(conn, batch, start_anchor=START) is False
    assert import_record_binding(conn, batch, start_anchor=START) is True
    stored = read_record_binding(conn, BINDING)
    assert stored is not None
    assert stored.batch == batch
    assert stored.start_anchor == START
    with pytest.raises(BindingConflictError):
        _ = import_record_binding(conn, batch, start_anchor="22" * 32)


def test_other_harnesses_are_an_explicit_gap(conn: sqlite3.Connection) -> None:
    with pytest.raises(UnsupportedHarnessError):
        _ = import_record_binding(conn, _batch(_lines(), harness="codex"), start_anchor=START)
    assert read_record_binding(conn, BINDING) is None


def test_matching_staged_copy_verifies(conn: sqlite3.Connection, tmp_path: Path) -> None:
    lines = _lines()
    _ = _record(tmp_path / "staged", lines)
    _ = import_record_binding(conn, _batch(lines), start_anchor=START)
    stored = read_record_binding(conn, BINDING)
    assert stored is not None
    check = verify_record_binding(tmp_path / "staged", WORKSPACE, stored, max_bytes=1 << 20)
    assert check.ok, check.failures


def test_changed_or_missing_records_fail_with_reasons(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    lines = _lines()
    _ = import_record_binding(conn, _batch(lines), start_anchor=START)
    stored = read_record_binding(conn, BINDING)
    assert stored is not None
    home = tmp_path / "staged"
    assert (
        verify_record_binding(home, WORKSPACE, stored, max_bytes=1 << 20).failures[0].reason
        == "unreadable"
    )
    changed = [*lines[:2], lines[2].replace(b"text 2", b"text X"), *lines[3:]]
    _ = _record(home, changed)
    reasons = {
        (f.reason, f.seq)
        for f in verify_record_binding(home, WORKSPACE, stored, max_bytes=1 << 20).failures
    }
    assert reasons == {("seal_anchor", None), ("anchor", "3")}
    assert (
        verify_record_binding(home, WORKSPACE, stored, max_bytes=8).failures[0].reason
        == "over_budget"
    )


def test_truncated_copy_is_rejected(conn: sqlite3.Connection, tmp_path: Path) -> None:
    lines = _lines()
    _ = _record(tmp_path / "staged", lines[:3])
    _ = import_record_binding(conn, _batch(lines), start_anchor=START)
    stored = read_record_binding(conn, BINDING)
    assert stored is not None
    check = verify_record_binding(tmp_path / "staged", WORKSPACE, stored, max_bytes=1 << 20)
    assert [f.reason for f in check.failures] == ["truncated"]


def test_a_linked_record_is_never_followed(conn: sqlite3.Connection, tmp_path: Path) -> None:
    lines = _lines()
    real = tmp_path / "real.jsonl"
    _ = real.write_bytes(b"".join(lines))
    link = project_record_path(tmp_path / "staged", WORKSPACE, SESSION)
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    _ = import_record_binding(conn, _batch(lines), start_anchor=START)
    stored = read_record_binding(conn, BINDING)
    assert stored is not None
    check = verify_record_binding(tmp_path / "staged", WORKSPACE, stored, max_bytes=1 << 20)
    assert [f.reason for f in check.failures] == ["unreadable"]


def test_a_reordered_request_replays_the_same_binding(conn: sqlite3.Connection) -> None:
    lines = _lines()
    assert import_record_binding(conn, _batch(lines), start_anchor=START) is False
    assert import_record_binding(conn, _batch(lines, reverse=True), start_anchor=START) is True
    stored = read_record_binding(conn, BINDING)
    assert stored is not None
    assert [row.seq for row in stored.batch.locators] == ["2", "3", "4"]


def test_a_second_batch_for_one_binding_is_a_conflict(conn: sqlite3.Connection) -> None:
    lines = _lines()
    _ = import_record_binding(conn, _batch(lines, first=1, last=2), start_anchor=START)
    with pytest.raises(BindingConflictError):
        _ = import_record_binding(conn, _batch(lines, first=1, last=3), start_anchor=START)


@pytest.mark.parametrize("anchor", ["g" * 64, "A" * 64, "1" * 63, ""])
def test_start_anchor_must_be_lowercase_hex_of_fixed_length(
    conn: sqlite3.Connection, anchor: str
) -> None:
    with pytest.raises(ValueError, match="start_anchor"):
        _ = import_record_binding(conn, _batch(_lines()), start_anchor=anchor)
    assert read_record_binding(conn, BINDING) is None


def test_import_needs_the_callers_open_transaction(tmp_path: Path) -> None:
    plain = sqlite3.connect(tmp_path / "plain.db", autocommit=True)
    ensure_binding_schema(plain)
    with pytest.raises(ValueError, match="open write transaction"):
        _ = import_record_binding(plain, _batch(_lines()), start_anchor=START)
    plain.close()


def test_a_failing_second_locator_leaves_nothing_after_the_caller_commits(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        ensure_binding_schema(conn)
        _ = conn.execute(
            "CREATE TRIGGER stop_second BEFORE INSERT ON provider_record_locators "
            "WHEN NEW.seq = '3' BEGIN SELECT RAISE(ABORT, 'second locator'); END"
        )
        with pytest.raises(sqlite3.DatabaseError, match="second locator"):
            _ = import_record_binding(conn, _batch(_lines()), start_anchor=START)
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        assert read_record_binding(conn, BINDING) is None
        assert conn.execute("SELECT COUNT(*) FROM provider_record_locators").fetchone() == (0,)


def test_a_wrong_block_is_rejected_by_the_formal_body_reader(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    lines = _lines()
    _ = _record(tmp_path / "staged", lines)
    _ = import_record_binding(conn, _batch(lines, block=999), start_anchor=START)
    stored = read_record_binding(conn, BINDING)
    assert stored is not None
    check = verify_record_binding(tmp_path / "staged", WORKSPACE, stored, max_bytes=1 << 20)
    assert [(f.reason, f.seq) for f in check.failures] == [
        ("body", "2"),
        ("body", "3"),
        ("body", "4"),
    ]


@pytest.mark.parametrize("refused_step", ["ROLLBACK", "RELEASE"])
def test_savepoint_cleanup_failure_prevents_an_outer_commit(
    tmp_path: Path, refused_step: str
) -> None:
    database = tmp_path / "agent.db"
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        ensure_binding_schema(conn)
        if refused_step == "ROLLBACK":
            _ = conn.execute(
                "CREATE TRIGGER stop_second BEFORE INSERT ON provider_record_locators "
                "WHEN NEW.seq = '3' BEGIN SELECT RAISE(ABORT, 'second locator'); END"
            )

    def authorize(
        action: int, step: str | None, name: str | None, _schema: str | None, _source: str | None
    ) -> int:
        if action == sqlite3.SQLITE_SAVEPOINT and (step, name) == (
            refused_step,
            "provider_record_binding",
        ):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with (
        pytest.raises(sqlite3.ProgrammingError, match="closed database"),
        write_transaction(database, darwin=False, timeout_s=1) as conn,
    ):
        conn.set_authorizer(authorize)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            _ = import_record_binding(conn, _batch(_lines()), start_anchor=START)

    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        assert read_record_binding(conn, BINDING) is None
        assert conn.execute("SELECT COUNT(*) FROM provider_record_locators").fetchone() == (0,)
        _ = conn.execute("DROP TRIGGER IF EXISTS stop_second")
        assert import_record_binding(conn, _batch(_lines()), start_anchor=START) is False


def test_a_link_swapped_in_after_the_first_read_is_never_followed(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    lines = _lines()
    home = tmp_path / "staged"
    record = _record(home, lines)
    forged = tmp_path / "forged.jsonl"
    _ = forged.write_bytes(b"".join(lines).replace(b"text 2", b"text X"))
    first_read = read_record_span

    def read_then_swap(
        claude_home: Path, workspace: Path, session: str, *, low: int, end: int, max_bytes: int
    ) -> bytes | LocatorMiss:
        data = first_read(claude_home, workspace, session, low=low, end=end, max_bytes=max_bytes)
        record.unlink()
        record.symlink_to(forged)
        return data

    _ = import_record_binding(conn, _batch(lines), start_anchor=START)
    stored = read_record_binding(conn, BINDING)
    assert stored is not None
    assert verify_record_binding(
        home, WORKSPACE, stored, max_bytes=1 << 20, read_span=read_then_swap
    ).ok


def test_the_binding_inventory_lists_every_stored_binding(conn: sqlite3.Connection) -> None:
    assert list_record_binding_ids(conn) == ()
    lines = _lines()
    other = UUID("0198c1a0-0000-7000-8000-000000000002")
    _ = import_record_binding(conn, _batch(lines), start_anchor=START)
    second = _batch(lines).model_copy(update={"binding_id": other})
    _ = import_record_binding(conn, second, start_anchor=START)
    assert list_record_binding_ids(conn) == (BINDING, other)
