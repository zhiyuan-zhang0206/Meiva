from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path

import pytest

from base.lm.harness import (
    FileSessionRegistry,
    SessionRecord,
)
from base.lm.harness.session import (
    BackgroundItem,
    BackgroundKind,
    BackgroundWork,
    decode_items,
    describe,
    encode_items,
    lost_work_note,
)

HARNESS = "claude_code"
NOW = time.time()


def _item(
    kind: BackgroundKind = BackgroundKind.CRON,
    text: str = "cron `* * * * *`: ping",
    *,
    until: float | None = None,
) -> BackgroundItem:
    return BackgroundItem(kind, text, until)


def test_a_description_is_one_collapsed_line_within_the_limit() -> None:
    assert describe("sleep   100;\n echo  done") == "sleep 100; echo done"
    long = describe("x" * 500)
    assert len(long) == 120 and long.endswith("…")


def test_an_item_stops_counting_after_its_until_and_none_never_ends() -> None:
    assert _item(until=None).pending_at(10**12)
    assert _item(until=NOW + 5).pending_at(NOW)
    assert not _item(until=NOW - 1).pending_at(NOW)
    work = BackgroundWork((_item(until=NOW - 1), _item(until=None)))
    assert len(work.pending_at(NOW).items) == 1


def test_the_lost_note_names_every_pending_item_and_skips_the_ended_ones() -> None:
    note = lost_work_note(
        [
            _item(BackgroundKind.COMMAND, "sleep 100"),
            _item(BackgroundKind.WAKEUP, "wakeup with the prompt: check CI", until=NOW + 60),
            _item(BackgroundKind.CRON, "already fired", until=NOW - 60),
        ],
        harness="claude_code",
        now=NOW,
    )
    assert note is not None
    assert "claude_code CLI process" in note and "restarted" in note
    assert "- background command: sleep 100" in note
    assert "- scheduled wakeup: wakeup with the prompt: check CI" in note
    assert "already fired" not in note
    assert lost_work_note([_item(until=NOW - 1)], harness="codex", now=NOW) is None
    assert lost_work_note([], harness="codex", now=NOW) is None


def test_items_survive_the_record_encoding_and_a_malformed_entry_is_refused() -> None:
    items = (
        _item(until=NOW + 9),
        BackgroundItem(
            BackgroundKind.COMMAND,
            "sleep 1",
            item_id="task-7128",
            started_at=NOW - 5,
        ),
        BackgroundItem(
            BackgroundKind.AGENT,
            "Lead Worker (conv-1)",
            until=NOW + 120,
            item_id="conv-1",
            active_workers_count=3,
        ),
    )
    encoded = encode_items(items)
    assert "active_workers_count" not in encoded[1]
    assert encoded[2]["active_workers_count"] == 3
    assert decode_items(encoded, source="test") == items
    legacy = [{"kind": "command", "description": "legacy cmd", "until": None}]
    assert decode_items(legacy, source="legacy") == (
        BackgroundItem(BackgroundKind.COMMAND, "legacy cmd", None, None, None, 0),
    )
    with pytest.raises(TypeError, match="must be a list"):
        _ = decode_items({"kind": "cron"}, source="test")
    with pytest.raises(TypeError, match="needs a kind"):
        _ = decode_items([{"kind": "cron"}], source="test")
    with pytest.raises(ValueError, match="not a valid BackgroundKind"):
        _ = decode_items([{"kind": "nap", "description": "x"}], source="test")
    with pytest.raises(TypeError, match="until"):
        _ = decode_items([{"kind": "cron", "description": "x", "until": "soon"}], source="test")
    with pytest.raises(TypeError, match="item_id"):
        _ = decode_items([{"kind": "cron", "description": "x", "item_id": 123}], source="test")
    with pytest.raises(TypeError, match="started_at"):
        _ = decode_items([{"kind": "cron", "description": "x", "started_at": True}], source="test")
    with pytest.raises(TypeError, match="active_workers_count"):
        _ = decode_items(
            [{"kind": "agent", "description": "x", "active_workers_count": -1}], source="test"
        )
    with pytest.raises(TypeError, match="active_workers_count"):
        _ = decode_items(
            [{"kind": "agent", "description": "x", "active_workers_count": True}], source="test"
        )


def test_a_record_keeps_its_background(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    base = SessionRecord(
        agent_id=6984,
        session_id="sess-1",
        cwd="/w",
        model="m",
        created_at="2026-11-11T00:00:00+00:00",
        updated_at="2026-11-11T00:00:00+00:00",
        harness=HARNESS,
        generation=0,
    )
    registry.save(base)
    assert registry.load(6984, harness=HARNESS) == base

    with_work = replace(base, background=(_item(until=NOW + 9),))
    registry.save(with_work)
    assert registry.load(6984, harness=HARNESS) == with_work
