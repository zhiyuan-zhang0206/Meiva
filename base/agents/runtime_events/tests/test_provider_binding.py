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
    read_record_binding,
    verify_record_binding,
)
from base.db.sqlite.write import MIN_SQLITE_VERSION, write_transaction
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
    {"uuid": f"row-{i}", "type": "user", "sessionId": SESSION, "message": {"content": f"text {i}"}}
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
    lines: list[bytes], *, first: int = 1, last: int = 3, harness: str = "claude_code"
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
                    "block": 0,
                    "anchor": anchor_digest(ROWS[i]),
                }
                for i in range(first, last + 1)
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
