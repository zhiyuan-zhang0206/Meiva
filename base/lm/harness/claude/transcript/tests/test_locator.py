from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.lm.harness.claude.transcript.output_evidence import (
    LocatedRow,
    LocatorMiss,
    RecordLocator,
    RowRef,
    locate_row,
    read_located_row,
)

SESSION = "5a0c2c41-7760-4f78-b985-6f62d3a92a8b"
WORKSPACE = "/work/subagents"
FIXTURE = Path(__file__).parent / "fixtures" / "subagents" / "main.jsonl"
BUDGET = 1024 * 1024
TARGET = 23


def _lines() -> list[bytes]:
    return FIXTURE.read_bytes().splitlines()[21:30]


def _write(path: Path, lines: list[bytes]) -> None:
    _ = path.write_bytes(b"".join(line + b"\n" for line in lines))


def _locator(path: Path, lines: list[bytes]) -> RecordLocator:
    _write(path, lines)
    start = sum(len(line) + 1 for line in lines[: TARGET - 21])
    row = lines[TARGET - 21]
    ref = RowRef(start, start + len(row) + 1, str(json.loads(row)["uuid"]))
    found = locate_row(path, WORKSPACE, SESSION, ref, max_bytes=BUDGET)
    assert isinstance(found, RecordLocator)
    return found


@pytest.fixture
def record(tmp_path: Path) -> Path:
    return tmp_path / f"{SESSION}.jsonl"


def _read(path: Path, locator: RecordLocator) -> LocatedRow | LocatorMiss:
    return read_located_row(path, locator, max_bytes=BUDGET)


def test_the_row_reads_back_and_survives_appends(record: Path) -> None:
    lines = _lines()
    locator = _locator(record, lines[:3])
    first = _read(record, locator)
    assert isinstance(first, LocatedRow) and first.fields["uuid"] == locator.ref.uuid
    _write(record, lines)
    assert _read(record, locator) == first


def test_a_shorter_file_is_truncated(record: Path) -> None:
    lines = _lines()
    locator = _locator(record, lines)
    _write(record, lines[:2])
    assert _read(record, locator) == LocatorMiss("truncated")


def test_a_truncated_then_regrown_file_is_replaced(record: Path) -> None:
    lines = _lines()
    locator = _locator(record, lines)
    changed = [lines[0].replace(b"a", b"b", 1), *lines[1:]]
    _write(record, [*changed, b'{"type":"queue-operation"}'])
    assert _read(record, locator) == LocatorMiss("replaced")


def test_equal_length_rewrite_before_the_row_is_replaced(record: Path) -> None:
    lines = _lines()
    locator = _locator(record, lines)
    changed = [lines[0].replace(b"a", b"b", 1), *lines[1:]]
    assert len(b"".join(changed)) == len(b"".join(lines))
    _write(record, changed)
    assert _read(record, locator) == LocatorMiss("replaced")


def test_another_session_file_is_wrong_record_without_reading_it(
    record: Path, tmp_path: Path
) -> None:
    locator = _locator(record, _lines())
    other = tmp_path / "ffffffff-0000-4000-8000-000000000000.jsonl"
    _write(other, _lines())
    assert _read(other, locator) == LocatorMiss("wrong_record")


def test_another_workspace_is_wrong_record(record: Path) -> None:
    locator = _locator(record, _lines())
    elsewhere = RecordLocator("/work/other", locator.session, locator.ref, locator.prefix_sha256)
    assert _read(record, elsewhere) == LocatorMiss("wrong_record")


def test_a_miss_carries_no_text_of_the_file(record: Path) -> None:
    locator = _locator(record, _lines())
    _write(record, _lines()[:2])
    miss = _read(record, locator)
    assert isinstance(miss, LocatorMiss)
    assert set(vars(type(miss)).get("__slots__", ())) == {"reason"}


def test_a_missing_file_is_unreadable(record: Path) -> None:
    locator = _locator(record, _lines())
    record.unlink()
    assert _read(record, locator) == LocatorMiss("unreadable")
