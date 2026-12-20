from __future__ import annotations

from pathlib import Path

import pytest

from meiva_meta_harness.harness.session.evidence.model import Indeterminate
from meiva_meta_harness.harness.session.evidence.record import RecordSnapshot, read_record


@pytest.mark.parametrize(
    ("data", "budget", "reason"),
    [
        (b'{"type":"user"}\n', 8, "over_budget"),
        (b'{"type":"user"}', 64, "unsealed"),
        (b'{"type":"user"}\npartial\n', 64, "unreadable"),
        (b'{"type":"user"}\n[]\n', 64, "unreadable"),
        (b'{"type":"user"}\n\xff\n', 64, "unreadable"),
    ],
)
def test_incomplete_scan_produces_no_snapshot(
    tmp_path: Path, data: bytes, budget: int, reason: str
) -> None:
    path = tmp_path / "record.jsonl"
    _ = path.write_bytes(data)
    result = read_record(path, max_bytes=budget)
    assert isinstance(result, Indeterminate)
    assert result.reason == reason


def test_missing_file_and_directory_do_not_produce_a_snapshot(tmp_path: Path) -> None:
    for path in (None, tmp_path, tmp_path / "missing"):
        assert read_record(path, max_bytes=64) == Indeterminate("unreadable")


def test_exact_budget_includes_the_last_complete_row(tmp_path: Path) -> None:
    path = tmp_path / "record.jsonl"
    blob = b'{"x":1}\n{"x":2}\n'
    _ = path.write_bytes(blob)
    result = read_record(path, max_bytes=len(blob))
    assert isinstance(result, RecordSnapshot)
    assert [(row.offset, row.end) for row in result.rows] == [(0, 8), (8, 16)]
