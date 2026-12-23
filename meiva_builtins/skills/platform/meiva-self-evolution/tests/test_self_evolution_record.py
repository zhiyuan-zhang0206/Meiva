from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

import pytest

from base.api_contracts.conversation.timeline_v4 import TimelineItemV4
from meiva_builtins.skills.tests.skill_script import load_skill_script

record = cast(Any, load_skill_script("platform", "meiva-self-evolution", "scripts", "record.py"))

_START = datetime(2026, 1, 8, tzinfo=UTC)
_END = datetime(2026, 1, 15, tzinfo=UTC)
_SUBJECT = record.Subject("0190a000-0000-7000-8000-000000000001", 7, "meiva", None)


def _item(seq: int, kind: str, payload: str, *, day: int = 10, **fields: Any) -> TimelineItemV4:
    return TimelineItemV4.model_validate(
        {
            "seq": str(seq),
            "rev": str(seq),
            "item_id": f"i{seq}",
            "kind": kind,
            "status": "completed",
            "payload": payload,
            "created_at": f"2026-01-{day:02d}T00:00:00Z",
            **fields,
        }
    )


def _user(seq: int, text: str, **fields: Any) -> TimelineItemV4:
    return _item(seq, "user_message", text, source="user", **fields)


def _reply(seq: int, text: str = "done", **fields: Any) -> TimelineItemV4:
    return _item(seq, "assistant_message", text, **fields)


def _output(seq: int, *, failed: bool) -> TimelineItemV4:
    return _item(seq, "tool_call_output", "out", meta={"tool_is_error": failed})


def _peer(seq: int, source: str, text: str) -> TimelineItemV4:
    return _item(seq, "system_note", text, note_type="peer_message", source=source)


def _build(*items: TimelineItemV4) -> Any:
    return record.build_record(_SUBJECT, items, _START, _END)


def test_the_task_is_the_first_message_however_old_and_the_rest_is_the_window() -> None:
    rec = _build(
        _user(1, "sort the sample list", day=1),
        _reply(2, "old reply", day=1),
        _user(3, "also the other one"),
        _reply(4),
    )

    assert rec["task_prompt"] == "sort the sample list"
    assert rec["followup_prompts"] == ["also the other one"]
    assert [line["text"] for line in rec["transcript"]] == ["also the other one", "done"]
    assert rec["label"] == "ok"


def test_a_window_without_work_makes_no_record() -> None:
    assert _build(_user(1, "task"), _reply(2, day=1), _user(3, "hello")) is None


def test_a_correction_is_not_a_followup() -> None:
    rec = _build(_user(1, "task"), _reply(2), _user(3, "wrong, use the other file"), _reply(4))

    assert rec["corrections"] == ["wrong, use the other file"]
    assert rec["followup_prompts"] == []
    assert rec["label"] == "fumbled"


def test_a_peer_other_than_the_sender_of_the_task_can_correct() -> None:
    rec = _build(
        _peer(1, "lead", "build the sample"),
        _reply(2),
        _peer(3, "lead", "do not stop yet"),
        _peer(4, "reviewer", "that is incorrect"),
    )

    assert rec["peer_feedback"] == [{"source": "reviewer", "content": "that is incorrect"}]


@pytest.mark.parametrize(
    ("tail", "label"),
    [
        ([_output(3, failed=True)], "failed"),
        ([_output(3, failed=True), _reply(4)], "ok"),
        ([_output(3, failed=True), _output(4, failed=False)], "ok"),
        ([_item(3, "system_note", "Turn failed.", source="status:failed")], "failed"),
    ],
)
def test_a_run_that_ends_in_a_failure_failed(tail: list[TimelineItemV4], label: str) -> None:
    rec = _build(_user(1, "task"), _item(2, "tool_call", "run()"), *tail)

    assert rec["label"] == label


def test_repeated_tool_failures_are_a_fumble() -> None:
    rec = _build(_user(1, "task"), *(_output(seq, failed=True) for seq in (2, 3, 4)), _reply(5))

    assert (rec["tool_failures"], rec["label"]) == (3, "fumbled")


def test_a_run_with_no_message_to_it_is_unknown() -> None:
    rec = _build(_reply(1))

    assert (rec["unknown_reason"], rec["label"]) == ("no_task", "unknown")


def test_skills_come_from_what_the_tool_calls_read() -> None:
    rec = _build(
        _user(1, "task"),
        _item(2, "tool_call", "meiva.help(meiva.skills.meiva_guide.troubleshooting)"),
        _item(3, "tool_call", "cat /srv/skills/meiva-memory/SKILL.md"),
        _item(4, "tool_call", '{"skill": "pack:review"}', meta={"tool_name": "Skill"}),
        _reply(5, "see meiva.help(meiva.skills.gmail)"),
    )

    assert rec["skills_touched"] == ["meiva-memory", "review", "troubleshooting"]
