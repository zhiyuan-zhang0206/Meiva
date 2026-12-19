import pytest
from pydantic import BaseModel

from base.agents.history.live_cursor import (
    AttachedCursor,
    LiveCursor,
    TimelineCursor,
    TimelineKey,
    validate_timeline_cursor,
)
from base.api_contracts.runtime_event import MAX_SEQ


def test_managed_order_places_cli_turns_after_their_anchor_and_before_later_rows() -> None:
    keys = [
        TimelineKey.cli_turn(2, 9),
        TimelineKey.inbox(2),
        TimelineKey.cli_turn(0, 3),
        TimelineKey.cli_turn(2, 4),
        TimelineKey.inbox(1),
        TimelineKey.cli_turn(1, 8),
    ]
    assert sorted(keys) == [
        TimelineKey.cli_turn(0, 3),
        TimelineKey.inbox(1),
        TimelineKey.cli_turn(1, 8),
        TimelineKey.inbox(2),
        TimelineKey.cli_turn(2, 4),
        TimelineKey.cli_turn(2, 9),
    ]
    assert keys[0] == TimelineKey(2, 1, 9)
    assert TimelineKey.inbox(2) != TimelineKey.cli_turn(2, 2)
    assert TimelineKey.cli_turn(2, 4) < TimelineKey.cli_turn(2, 9)
    assert TimelineKey.cli_turn(2, 9) == TimelineKey.cli_turn(2, 9)


def test_wire_keys_are_stable_decimal_strings() -> None:
    assert TimelineKey.inbox(42).wire_key == "inbox:42"
    assert TimelineKey.cli_turn(0, 7).wire_key == "cli:0:7"
    assert TimelineKey.cli_turn(MAX_SEQ, MAX_SEQ).wire_key == f"cli:{MAX_SEQ}:{MAX_SEQ}"


@pytest.mark.parametrize(
    "key",
    [
        TimelineKey.inbox(1),
        TimelineKey.inbox(MAX_SEQ),
        TimelineKey.cli_turn(0, 1),
        TimelineKey.cli_turn(MAX_SEQ, MAX_SEQ),
    ],
)
def test_managed_cursor_round_trips_boundaries(key: TimelineKey) -> None:
    encoded = TimelineCursor(key).encode()
    assert encoded == f"seq1:{key.anchor}:{key.rank}:{key.publication_id}"
    assert TimelineCursor.decode(encoded) == TimelineCursor(key)
    assert validate_timeline_cursor(encoded) == encoded


@pytest.mark.parametrize(
    "value",
    [
        "",
        "x" * 257,
        "seq1:1:0",
        "seq1:1:0:0:0",
        "seq2:1:0:0",
        "seq1:01:0:0",
        "seq1:1:00:0",
        "seq1:1:0:00",
        "seq1:-1:0:0",
        "seq1:0:0:0",
        "seq1:1:2:0",
        "seq1:1:0:1",
        "seq1:0:1:0",
        f"seq1:{MAX_SEQ + 1}:0:0",
        f"seq1:1:1:{MAX_SEQ + 1}",
        "seq1:1:0:0\n",
    ],
)
def test_malformed_or_out_of_range_managed_cursors_are_rejected(value: str) -> None:
    with pytest.raises(ValueError):
        _ = TimelineCursor.decode(value)
    with pytest.raises(ValueError):
        _ = validate_timeline_cursor(value)


def test_key_constructors_reject_out_of_range_and_bad_ranks() -> None:
    with pytest.raises(ValueError):
        _ = TimelineKey.inbox(0)
    with pytest.raises(ValueError):
        _ = TimelineKey.inbox(MAX_SEQ + 1)
    with pytest.raises(ValueError):
        _ = TimelineKey.cli_turn(0, 0)
    with pytest.raises(ValueError):
        _ = TimelineKey(1, 2, 1)
    with pytest.raises(ValueError):
        _ = TimelineKey(1, 0, 1)


def test_attached_cursor_round_trips_and_rejects_malformed_values() -> None:
    cursor = AttachedCursor("a" * 32, "b" * 32, 4096, 2048, 5, 9)
    encoded = cursor.encode()
    assert encoded == f"attached:{'a' * 32}:{'b' * 32}:1000:800:5:9"
    assert AttachedCursor.decode(encoded) == cursor

    record_free = AttachedCursor("record-free", "", 0, 0, 1, 2)
    assert record_free.encode() == "attached:record-free::0:0:1:2"
    assert AttachedCursor.decode(record_free.encode()) == record_free

    for bad in (
        "attached:",
        "attached:a:s:1",
        "attached::s:1:1:1:1",
        "attached:a:s:1:2:1:1",
        "attached:a::1:0:1:1",
        "attached:a:s:0:0:1:1",
        "attached:a:s:01:0:1:1",
        "attached:a:s:G:0:1:1",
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
    managed = TimelineCursor(TimelineKey.inbox(3)).encode()
    attached = AttachedCursor("record-free", "", 0, 0, 1, 2).encode()
    assert _CursorBox(cursor=managed).cursor == managed
    assert _CursorBox(cursor=attached).cursor == attached
    with pytest.raises(ValueError):
        _ = _CursorBox(cursor="seq1:3:0:0:extra")
    with pytest.raises(ValueError):
        _ = _CursorBox(cursor="x" * 257)
