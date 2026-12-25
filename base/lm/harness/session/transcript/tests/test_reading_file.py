from __future__ import annotations

import json
import tracemalloc
from hashlib import sha256
from pathlib import Path

import pytest

from base.lm.harness.session.transcript.record_file import (
    MAX_BLOCK_BYTES,
    FileRow,
    RecordFile,
    RecordPrefix,
    RecordReadBudgetError,
)


def record(tmp_path: Path, raw: bytes) -> RecordFile:
    path = tmp_path / "record.jsonl"
    _ = path.write_bytes(raw)
    return RecordFile(path)


def row(value: str) -> bytes:
    return (json.dumps({"value": value}) + "\n").encode()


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


def test_an_offset_inside_a_row_is_not_qualified(tmp_path: Path) -> None:
    assert record(tmp_path, row("committed")).row_at(1) is None


def test_partial_target_is_not_a_complete_row(tmp_path: Path) -> None:
    prefix = row("committed")
    file = record(tmp_path, prefix + b'{"value":"unfinished"}')

    assert file.row_at(len(prefix)) is None


def test_over_budget_target_is_not_returned(tmp_path: Path) -> None:
    file = record(tmp_path, row("x" * (MAX_BLOCK_BYTES + 1)))

    assert file.row_at(0) is None


def test_stream_rows_after_verifies_prefix_across_chunks_and_hashes_last_valid(
    tmp_path: Path,
) -> None:
    first = row("a" * (270 * 1024))
    bad = b"\xff\xfeinvalid\n{broken\n[]\n"
    second = row("has\x00nul")
    trailing_bad = b"{still-bad\n"
    partial = b'{"value":"unterminated"'
    file = record(tmp_path, first + bad + second + trailing_bad + partial)

    prefix = file.count_prefix()
    assert prefix is not None

    seen: list[FileRow] = []
    result = file.stream_rows_after(0, on_row=seen.append, prefix=prefix, hash_last_row=True)

    assert result.matches_prefix is True
    assert result.end == len(first) + len(bad) + len(second) + len(trailing_bad)
    assert len(seen) == 2
    assert (seen[0].offset, seen[0].end) == (0, len(first))
    assert seen[1].offset == len(first) + len(bad)
    assert seen[1].row["value"] == "hasnul"
    assert result.last_row_span == (seen[1].offset, seen[1].end)
    assert result.last_row_sha256 == sha256(second).digest()
    assert file.span_matches_sha256(seen[1].offset, seen[1].end, result.last_row_sha256)
    assert not file.span_matches_sha256(seen[1].offset + 1, seen[1].end, result.last_row_sha256)
    assert not file.span_matches_sha256(seen[1].offset, seen[1].end, sha256(first).digest())
    assert not file.span_matches_sha256(seen[1].offset, file.size() + 10, result.last_row_sha256)


def test_stream_rows_after_handles_prefix_mismatch_and_partial_only_file(tmp_path: Path) -> None:
    file = record(tmp_path, row("a"))
    prefix = file.count_prefix()
    assert prefix is not None
    wrong_prefix = RecordPrefix(prefix.file_id, prefix.end, prefix.count, b"\x00" * 32)
    mismatched = file.stream_rows_after(0, on_row=lambda _r: None, prefix=wrong_prefix)
    assert mismatched.matches_prefix is False

    empty_file = record(tmp_path, b"partial-only")
    empty_prefix = empty_file.count_prefix()
    assert empty_prefix is not None and empty_prefix.end == 0
    empty_result = empty_file.stream_rows_after(
        0, on_row=lambda _r: None, prefix=empty_prefix, hash_last_row=True
    )
    assert empty_result.end == 0 and empty_result.last_row_span is None
    assert empty_result.matches_prefix is True
    assert empty_result.last_row_sha256 == b""


def test_stream_rows_after_respects_max_bytes_and_max_row_bytes(tmp_path: Path) -> None:
    small = row("s" * 100)
    big = row("b" * (512 * 1024))
    after = row("after")
    file = record(tmp_path, small + big + after)

    first_batch: list[FileRow] = []
    r1 = file.stream_rows_after(0, on_row=first_batch.append, max_bytes=256 * 1024)
    assert r1.end == len(small)
    assert [item.row["value"] for item in first_batch] == ["s" * 100]

    second_batch: list[FileRow] = []
    r2 = file.stream_rows_after(
        r1.end,
        on_row=second_batch.append,
        max_bytes=256 * 1024,
        max_row_bytes=len(big),
    )
    assert r2.end == len(small) + len(big)
    assert len(second_batch) == 1 and second_batch[0].offset == len(small)

    with pytest.raises(RecordReadBudgetError):
        _ = file.stream_rows_after(r1.end, on_row=lambda _r: None, max_row_bytes=len(big) - 1)

    unterminated = record(tmp_path, b"x" * 1024)
    with pytest.raises(RecordReadBudgetError):
        _ = unterminated.stream_rows_after(0, on_row=lambda _r: None, max_row_bytes=512)


def test_stream_rows_after_resets_large_line_buffer_without_retaining_file(tmp_path: Path) -> None:
    payload = row("g" * (2 * 1024 * 1024))
    file = record(tmp_path, payload * 8)
    assert file.size() > 16 * 1024 * 1024

    count = 0

    def on_row(_row: FileRow) -> None:
        nonlocal count
        count += 1

    tracemalloc.start()
    result = file.stream_rows_after(0, on_row=on_row)
    cur, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert count == 8 and result.end == file.size()
    assert cur < 1024 * 1024
    # Streaming a 16+ MiB file of 2 MiB rows must stay well under whole-file buffering.
    assert peak < 10 * 1024 * 1024


def test_stream_rows_after_reports_file_id_change_on_replacement(tmp_path: Path) -> None:
    path = tmp_path / "record.jsonl"
    _ = path.write_bytes(row("one"))
    file = RecordFile(path)
    first = file.stream_rows_after(0, on_row=lambda _r: None)

    replacement = tmp_path / "replacement.jsonl"
    _ = replacement.write_bytes(row("two"))
    _ = replacement.replace(path)

    second = file.stream_rows_after(0, on_row=lambda _r: None)
    assert second.file_id != first.file_id
