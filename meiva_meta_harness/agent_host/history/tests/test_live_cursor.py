import pytest
from pydantic import BaseModel

from base.api_contracts.conversation.live_cursor import (
    AttachedCursor,
    LiveCursor,
    TimelineCursor,
    validate_timeline_cursor,
)
from base.api_contracts.runtime_event import MAX_SEQ


@pytest.mark.parametrize("seq", [1, MAX_SEQ])
def test_managed_cursor_round_trips_boundaries(seq: int) -> None:
    encoded = TimelineCursor(seq).encode()
    assert encoded == f"seq1:{seq}"
    assert TimelineCursor.decode(encoded) == TimelineCursor(seq)
    assert validate_timeline_cursor(encoded) == encoded


@pytest.mark.parametrize(
    "value",
    [
        "",
        "x" * 257,
        "seq1:",
        "seq1:0",
        "seq1:01",
        "seq1:-1",
        "seq1:1:0",
        "seq1:1:0:0",
        "seq2:1",
        f"seq1:{MAX_SEQ + 1}",
        "seq1:1\n",
    ],
)
def test_malformed_or_out_of_range_managed_cursors_are_rejected(value: str) -> None:
    with pytest.raises(ValueError):
        _ = TimelineCursor.decode(value)
    with pytest.raises(ValueError):
        _ = validate_timeline_cursor(value)


@pytest.mark.parametrize("seq", [0, MAX_SEQ + 1, True])
def test_managed_cursor_constructor_rejects_out_of_range_values(seq: int) -> None:
    with pytest.raises(ValueError):
        _ = TimelineCursor(seq)


def test_attached_cursor_round_trips_and_rejects_malformed_values() -> None:
    cursor = AttachedCursor("a" * 32, "b" * 32, 4096, 2048, 5)
    encoded = cursor.encode()
    assert encoded == f"attached:{'a' * 32}:{'b' * 32}:1000:800:5"
    assert AttachedCursor.decode(encoded) == cursor

    record_free = AttachedCursor("record-free", "", 0, 0, 0)
    assert record_free.encode() == "attached:record-free::0:0:0"
    assert AttachedCursor.decode(record_free.encode()) == record_free

    for bad in (
        "attached:",
        "attached:a:s:1",
        "attached::s:1:1:1",
        "attached:a:s:1:2:1",
        "attached:a::1:0:1",
        "attached:a:s:0:0:0",
        "attached:a:s:01:0:1",
        "attached:a:s:G:0:1",
        "seq1:1:0:1",
        "attached:" + "a" * 300,
    ):
        with pytest.raises(ValueError):
            _ = AttachedCursor.decode(bad)
        with pytest.raises(ValueError):
            _ = validate_timeline_cursor(bad)


class _CursorBox(BaseModel):
    cursor: LiveCursor


def test_live_cursor_pydantic_alias_accepts_both_formats_and_rejects_unknown() -> None:
    managed = TimelineCursor(3).encode()
    attached = AttachedCursor("record-free", "", 0, 0, 0).encode()
    assert _CursorBox(cursor=managed).cursor == managed
    assert _CursorBox(cursor=attached).cursor == attached
    with pytest.raises(ValueError):
        _ = _CursorBox(cursor="seq1:3:extra")
    with pytest.raises(ValueError):
        _ = _CursorBox(cursor="x" * 257)
