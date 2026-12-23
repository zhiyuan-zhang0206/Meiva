# meiva:note
# The shape of one self-evolution dataset record: `record.build_record` writes it, `label` and
# `mine` read it. The one check of a record read from a file happens where that file is read
# (`mine.load_records`).
# meiva:link meiva_builtins/skills/platform/meiva-self-evolution/docs/collection.md
from __future__ import annotations

from typing import NotRequired, TypedDict


class PeerFeedback(TypedDict):
    source: str
    content: str


class Line(TypedDict):
    kind: str
    at: str | None
    text: str
    tool_is_error: NotRequired[bool]


# meiva:note
# A record before its outcome tier is known: everything `label.label` decides from.
class RecordBody(TypedDict):
    agent: str
    alias: int | None
    harness: str
    label_text: str | None
    task_prompt: str
    followup_prompts: list[str]
    corrections: list[str]
    peer_feedback: list[PeerFeedback]
    transcript: list[Line]
    final_output: str
    skills_touched: list[str]
    turns: int
    failed_turns: int
    interrupted_turns: int
    tool_failures: int
    ended_in_failure: bool
    compactions: int
    unknown_reason: str | None


class Record(RecordBody):
    label: str
