from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Protocol, TypedDict, cast

import pytest

from base.api_contracts.conversation.timeline_v4 import TimelineItemV4
from meiva_builtins.skills.tests.skill_script import load_skill_script


class _Line(TypedDict):
    text: str


class _Record(TypedDict):
    task_prompt: str
    followup_prompts: list[str]
    corrections: list[str]
    transcript: list[_Line]
    label: str


class _Subject(Protocol):
    pass


class _SubjectFactory(Protocol):
    def __call__(
        self, agent: str, alias: int | None, harness: str, label_text: str | None
    ) -> _Subject: ...


class _RecordModule(Protocol):
    Subject: _SubjectFactory

    def build_record(
        self, subject: _Subject, items: Sequence[TimelineItemV4], start: datetime, end: datetime
    ) -> _Record | None: ...


record = cast(
    _RecordModule, load_skill_script("platform", "meiva-self-evolution", "scripts", "record.py")
)

_START = datetime(2026, 1, 8, tzinfo=UTC)
_END = datetime(2026, 1, 15, tzinfo=UTC)
_SUBJECT = record.Subject("0190a000-0000-7000-8000-000000000001", 7, "meiva", None)


def _item(seq: int, kind: str, payload: str, *, day: int = 10, **fields: object) -> TimelineItemV4:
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


def _user(seq: int, text: str, *, day: int = 10) -> TimelineItemV4:
    return _item(seq, "user_message", text, day=day, source="user")


def _reply(seq: int, text: str = "done", *, day: int = 10) -> TimelineItemV4:
    return _item(seq, "assistant_message", text, day=day)


def _output(seq: int, *, failed: bool) -> TimelineItemV4:
    return _item(seq, "tool_call_output", "out", meta={"tool_is_error": failed})


def _build(*items: TimelineItemV4) -> _Record:
    built = record.build_record(_SUBJECT, items, _START, _END)
    assert built is not None
    return built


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


def test_a_correction_is_not_a_followup() -> None:
    rec = _build(_user(1, "task"), _reply(2), _user(3, "wrong, use the other file"), _reply(4))

    assert rec["corrections"] == ["wrong, use the other file"]
    assert rec["followup_prompts"] == []
    assert rec["label"] == "fumbled"


@pytest.mark.parametrize(
    ("tail", "label"),
    [
        ([_output(3, failed=True)], "failed"),
        ([_output(3, failed=True), _reply(4)], "ok"),
    ],
)
def test_a_run_that_ends_in_a_failure_failed(tail: list[TimelineItemV4], label: str) -> None:
    rec = _build(_user(1, "task"), _item(2, "tool_call", "run()"), *tail)

    assert rec["label"] == label
