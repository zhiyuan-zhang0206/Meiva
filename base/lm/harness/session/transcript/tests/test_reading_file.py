from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.lm.harness.session.transcript.record_file import (
    MAX_BLOCK_BYTES,
    RecordFile,
)


def record(tmp_path: Path, raw: bytes) -> RecordFile:
    path = tmp_path / "record.jsonl"
    path.write_bytes(raw)
    return RecordFile(path)


def row(value: str) -> bytes:
    return (json.dumps({"value": value}) + "\n").encode()


def test_row_count_matches_decoded_complete_rows(tmp_path: Path) -> None:
    raw = row("first") + b"\n[1, 2]\ninvalid JSON\n\xff\n" + row("second") + b'{"partial":true}'
    file = record(tmp_path, raw)

    assert file.row_count() == len(file.rows_after(0).rows) == 2


def test_prefix_counts_a_row_spanning_chunks_and_excludes_the_incomplete_tail(
    tmp_path: Path,
) -> None:
    valid = row("x" * 200_000)
    file = record(tmp_path, valid + b"[]\n" + b"x" * 200_000)

    prefix = file.count_prefix()

    assert prefix is not None
    assert (prefix.end, prefix.count) == (len(valid) + 3, 1)
    block = file.rows_after(0)
    assert (block.file_id, block.end, len(block.rows)) == (prefix.file_id, prefix.end, 1)


def test_inclusive_row_larger_than_an_old_forward_radius_is_complete(tmp_path: Path) -> None:
    prefix, target, following = row("before"), row("x" * (9 * 1024 * 1024)), row("after")
    file = record(tmp_path, prefix + target + following + b'{"partial":')

    found = file.row_at(len(prefix))

    assert found is not None and found.end == len(prefix) + len(target)
    assert len(str(found.row["value"])) == 9 * 1024 * 1024
    assert file.rows_forward(found.end).rows[0].row["value"] == "after"


@pytest.mark.parametrize("offset", [1, 1000])
def test_inside_row_and_outside_source_are_not_qualified(tmp_path: Path, offset: int) -> None:
    assert record(tmp_path, row("committed")).row_at(offset) is None


def test_partial_target_is_not_a_complete_row(tmp_path: Path) -> None:
    prefix = row("committed")
    file = record(tmp_path, prefix + b'{"value":"unfinished"}')

    assert file.row_at(len(prefix)) is None


def test_over_budget_target_is_not_returned(tmp_path: Path) -> None:
    file = record(tmp_path, row("x" * (MAX_BLOCK_BYTES + 1)))

    assert file.row_at(0) is None
