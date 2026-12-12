from __future__ import annotations

import shutil
from dataclasses import fields, replace
from pathlib import Path

import pytest

from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.output_evidence import (
    ClaudeTurnRecord,
    LocatedRow,
    LocatorMiss,
    RecordLocator,
    RowRef,
    bind_locator,
    read_claude_turn_record,
    read_located_row,
)
from base.lm.harness.session.evidence.model import InputAttempt, RecordBinding

SESSION = "5a0c2c41-7760-4f78-b985-6f62d3a92a8b"
WORKSPACE = "/work/subagents"
FIXTURE = Path(__file__).parent / "fixtures" / "subagents" / "main.jsonl"
BUDGET = 1024 * 1024
INPUT_A = b"72114e33-0b94-4916-a88f-eaaced41f575"


def _lines() -> list[bytes]:
    return [
        line.replace(INPUT_A, key_uuid("A").encode())
        for line in FIXTURE.read_bytes().splitlines()[21:28]
    ]


def _write(path: Path, lines: list[bytes], tail: bytes = b"") -> None:
    _ = path.write_bytes(b"".join(line + b"\n" for line in lines) + tail)


@pytest.fixture
def record(tmp_path: Path) -> Path:
    return tmp_path / f"{SESSION}.jsonl"


def _read(path: Path, *, budget: int = BUDGET) -> ClaudeTurnRecord:
    attempt = InputAttempt(RecordBinding("binding-1", SESSION, 1), "attempt-A", "A")
    return read_claude_turn_record(path, attempt, max_bytes=budget)


def _bound(path: Path, lines: list[bytes]) -> tuple[ClaudeTurnRecord, RecordLocator]:
    _write(path, lines[:5])
    record = _read(path)
    assert record.output_row is not None
    locator = bind_locator(record, record.output_row, WORKSPACE)
    assert locator is not None
    return record, locator


def _fetch(path: Path, locator: RecordLocator, *, budget: int = BUDGET) -> LocatedRow | LocatorMiss:
    return read_located_row(path, locator, max_bytes=budget)


def test_the_row_reads_back_and_survives_appends_and_a_half_tail(record: Path) -> None:
    lines = _lines()
    _, locator = _bound(record, lines)
    first = _fetch(record, locator)
    assert isinstance(first, LocatedRow) and first.fields["uuid"] == locator.ref.uuid
    _write(record, lines)
    assert _fetch(record, locator) == first
    _write(record, lines, tail=lines[0][:30])
    assert _fetch(record, locator) == first


def test_a_long_tail_does_not_evict_an_old_row(record: Path) -> None:
    _, locator = _bound(record, _lines())
    with record.open("ab") as handle:
        _ = handle.write(b'{"type":"queue-operation"}\n' * 200)
    assert record.stat().st_size > locator.ref.end * 2
    assert isinstance(_fetch(record, locator, budget=locator.ref.end), LocatedRow)
    assert _fetch(record, locator, budget=locator.ref.end - 1) == LocatorMiss("over_budget")


def test_a_shorter_file_is_truncated(record: Path) -> None:
    lines = _lines()
    _, locator = _bound(record, lines)
    with record.open("r+b") as handle:
        _ = handle.truncate(locator.ref.offset)
    assert _fetch(record, locator) == LocatorMiss("truncated")


def test_an_equal_length_rewrite_is_replaced_and_cannot_mint_a_new_locator(record: Path) -> None:
    lines = _lines()
    old, locator = _bound(record, lines)
    changed = [lines[0].replace(b"a", b"b", 1), *lines[1:5]]
    assert len(b"".join(changed)) == len(b"".join(lines[:5]))
    _write(record, changed)
    assert _fetch(record, locator) == LocatorMiss("replaced")
    assert old.output_row is not None
    forged = replace(old.output_row, uuid="forged")
    assert bind_locator(old, forged, WORKSPACE) is None
    assert bind_locator(old, replace(old.output_row, end=old.output_row.end + 1), WORKSPACE) is None


def test_a_file_swapped_in_at_the_same_path_is_replaced(record: Path, tmp_path: Path) -> None:
    lines = _lines()
    _, locator = _bound(record, lines)
    staged = tmp_path / "staged"
    _ = shutil.copyfile(record, staged)
    _ = staged.replace(record)
    assert _fetch(record, locator) == LocatorMiss("replaced")


def test_a_same_named_copy_elsewhere_is_wrong_record_without_a_read(
    record: Path, tmp_path: Path
) -> None:
    _, locator = _bound(record, _lines())
    elsewhere = tmp_path / "isolated"
    elsewhere.mkdir()
    copy = elsewhere / record.name
    _ = shutil.copyfile(record, copy)
    assert _fetch(copy, locator) == LocatorMiss("wrong_record")


def test_another_workspace_or_session_in_the_row_is_wrong_record(record: Path) -> None:
    _, locator = _bound(record, _lines())
    assert _fetch(record, replace(locator, workspace="/work/other")) == LocatorMiss("wrong_record")
    assert _fetch(record, replace(locator, session="other")) == LocatorMiss("wrong_record")


def test_a_miss_carries_only_a_reason_and_a_deleted_file_is_unreadable(record: Path) -> None:
    _, locator = _bound(record, _lines())
    record.unlink()
    miss = _fetch(record, locator)
    assert miss == LocatorMiss("unreadable")
    assert [field.name for field in fields(LocatorMiss)] == ["reason"]


def test_an_unreadable_record_binds_no_locator(record: Path) -> None:
    _write(record, _lines()[:5], tail=b"{")
    unread = _read(record)
    assert unread.source is None
    ref = RowRef(0, 1, "x")
    assert bind_locator(unread, ref, WORKSPACE) is None
