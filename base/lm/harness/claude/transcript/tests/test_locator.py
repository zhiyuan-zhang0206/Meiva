from __future__ import annotations

import os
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
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.session.evidence.model import Indeterminate, InputAttempt, RecordBinding

SESSION = "5a0c2c41-7760-4f78-b985-6f62d3a92a8b"
WORKSPACE = Path("/work/subagents")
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
    path = project_record_path(tmp_path / "claude", WORKSPACE, SESSION)
    path.parent.mkdir(parents=True)
    return path


def _read(path: Path, *, budget: int = BUDGET) -> ClaudeTurnRecord:
    attempt = InputAttempt(RecordBinding("binding-1", SESSION, 1), "attempt-A", "A")
    return read_claude_turn_record(path.parents[2], WORKSPACE, attempt, max_bytes=budget)


def _bound(path: Path, lines: list[bytes]) -> tuple[ClaudeTurnRecord, RecordLocator]:
    _write(path, lines[:5])
    record = _read(path)
    assert record.output_row is not None
    locator = bind_locator(record, record.output_row)
    assert locator is not None
    return record, locator


def _fetch(path: Path, locator: RecordLocator, *, budget: int = BUDGET) -> LocatedRow | LocatorMiss:
    return read_located_row(path.parents[2], locator, max_bytes=budget)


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
    assert bind_locator(old, forged) is None
    assert bind_locator(old, replace(old.output_row, end=old.output_row.end + 1)) is None


def test_a_file_swapped_in_at_the_same_path_is_replaced(record: Path, tmp_path: Path) -> None:
    lines = _lines()
    _, locator = _bound(record, lines)
    staged = tmp_path / "staged"
    _ = shutil.copyfile(record, staged)
    _ = staged.replace(record)
    assert _fetch(record, locator) == LocatorMiss("replaced")


def test_a_same_named_copy_in_another_claude_home_is_wrong_record(
    record: Path, tmp_path: Path
) -> None:
    _, locator = _bound(record, _lines())
    other = project_record_path(tmp_path / "isolated", WORKSPACE, SESSION)
    other.parent.mkdir(parents=True)
    _ = shutil.copyfile(record, other)
    assert read_located_row(other.parents[2], locator, max_bytes=BUDGET) == LocatorMiss(
        "wrong_record"
    )


def test_another_workspace_or_session_resolves_elsewhere_and_is_wrong_record(record: Path) -> None:
    _, locator = _bound(record, _lines())
    assert _fetch(record, replace(locator, workspace="/work/other")) == LocatorMiss("wrong_record")
    assert _fetch(record, replace(locator, session="other")) == LocatorMiss("wrong_record")


def test_a_record_under_another_session_name_or_project_never_binds(tmp_path: Path) -> None:
    home = tmp_path / "claude"
    attempt = InputAttempt(RecordBinding("binding-1", SESSION, 1), "attempt-A", "A")
    wrong_name = project_record_path(home, WORKSPACE, "other-session")
    wrong_name.parent.mkdir(parents=True)
    _write(wrong_name, _lines()[:5])
    wrong_project = project_record_path(home, Path("/work/elsewhere"), SESSION)
    wrong_project.parent.mkdir(parents=True)
    _write(wrong_project, _lines()[:5])
    unread = read_claude_turn_record(home, WORKSPACE, attempt, max_bytes=BUDGET)
    assert unread.source is None and unread.input_row is None
    assert unread.reconciled.output == Indeterminate("unreadable")


@pytest.mark.parametrize(("offset", "end"), [(0, -1), (-5, 100), (50, 50), (60, 50)])
def test_a_corrupt_range_misses_before_any_read(record: Path, offset: int, end: int) -> None:
    _, locator = _bound(record, _lines())
    corrupt = replace(locator, ref=RowRef(offset, end, locator.ref.uuid))
    assert _fetch(record, corrupt) == LocatorMiss("unreadable")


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
    assert bind_locator(unread, ref) is None


def _swap_for_link(target: Path, real: Path) -> None:
    moved = real.with_name(real.name + ".real")
    _ = target.rename(moved)
    target.symlink_to(moved)


def test_a_trusted_root_alias_binds_and_reads_back(record: Path, tmp_path: Path) -> None:
    _write(record, _lines()[:5])
    alias = tmp_path / "alias"
    alias.symlink_to(record.parents[2])
    bound = read_claude_turn_record(
        alias, WORKSPACE, InputAttempt(RecordBinding("b", SESSION, 1), "a", "A"), max_bytes=BUDGET
    )
    assert bound.output_row is not None
    locator = bind_locator(bound, bound.output_row)
    assert locator is not None
    assert isinstance(read_located_row(alias, locator, max_bytes=BUDGET), LocatedRow)
    assert isinstance(read_located_row(record.parents[2], locator, max_bytes=BUDGET), LocatedRow)


def test_a_linked_project_or_record_is_refused_on_the_first_read(
    record: Path, tmp_path: Path
) -> None:
    _write(record, _lines()[:5])
    attempt = InputAttempt(RecordBinding("b", SESSION, 1), "a", "A")
    linked_file = tmp_path / "file-link"
    project = project_record_path(linked_file, WORKSPACE, SESSION)
    project.parent.mkdir(parents=True)
    project.symlink_to(record)
    linked_dir = tmp_path / "dir-link"
    linked_project = project_record_path(linked_dir, WORKSPACE, SESSION)
    linked_project.parent.parent.mkdir(parents=True)
    linked_project.parent.symlink_to(record.parent)
    for home in (linked_file, linked_dir):
        read = read_claude_turn_record(home, WORKSPACE, attempt, max_bytes=BUDGET)
        assert read.source is None and read.reconciled.output == Indeterminate("unreadable")


def test_a_link_placed_after_binding_is_refused_on_read_back(record: Path) -> None:
    _, locator = _bound(record, _lines())
    _swap_for_link(record, record)
    assert _fetch(record, locator) == LocatorMiss("unreadable")
    record.unlink()
    record.with_name(record.name + ".real").rename(record)
    assert isinstance(_fetch(record, locator), LocatedRow)
    _swap_for_link(record.parent, record.parent)
    assert _fetch(record, locator) == LocatorMiss("unreadable")


def test_a_special_file_is_refused_without_blocking(record: Path) -> None:
    os.mkfifo(record)
    attempt = InputAttempt(RecordBinding("b", SESSION, 1), "a", "A")
    read = read_claude_turn_record(record.parents[2], WORKSPACE, attempt, max_bytes=BUDGET)
    assert read.source is None and read.reconciled.output == Indeterminate("unreadable")
