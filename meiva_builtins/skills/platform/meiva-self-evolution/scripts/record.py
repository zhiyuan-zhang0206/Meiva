# meiva:note
# One dataset record from one Agent's whole timeline and a time window, as values only. The task is
# the first message that reached the Agent, however long ago; everything else is read from the items
# inside the window. A window with no reply and no tool call in it makes no record.
# meiva:link meiva_builtins/skills/platform/meiva-self-evolution/docs/collection.md
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).parent))

from label import label
from record_shape import Line, PeerFeedback, Record, RecordBody

from base.api_contracts.conversation.timeline_v4 import TimelineItemKind, TimelineItemV4
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

# One transcript line is cut here; the timeline still holds the whole text.
LINE_CHARS = 4000

_HUMAN_SOURCES = frozenset({"user", "native"})
_CORRECTION_KEYWORDS = (
    "\u4e0d\u5bf9",
    "\u9519\u4e86",
    "\u91cd\u65b0",
    "\u4e0d\u8981",
    "\u6539\u6210",
    "\u5e94\u8be5\u662f",
    "\u4e0d\u662f\u8fd9\u6837",
    "\u641e\u9519\u4e86",
    "\u7ea0\u6b63",
    "\u4fee\u6b63\u4e00\u4e0b",
    "\u4e0d\u662f\u8fd9\u4e2a",
    "\u522b\u8fd9\u6837",
    "\u4e0d\u662f\u8ba9\u4f60",
    "\u4f60\u6ca1\u7406\u89e3",
    "\u7406\u89e3\u9519\u4e86",
    "\u9519\u8bef",
    "\u6709\u8bef",
    "\u8bef\u5bfc",
    "wrong",
    "incorrect",
    "don't",
    "do not",
    "should be",
    "instead",
    "actually",
    "no,",
    "fix this",
    "correct this",
    "not right",
    "mistake",
    "you misunderstood",
    "that's not",
    "redo",
    "re-do",
    "try again",
)
_PEER_KEYWORDS = (
    "\u4f60\u90a3\u4e2a",
    "\u4f60\u6ca1",
    "\u522b\u7528",
    "\u4fee\u4e00\u4e0b",
    "\u8fd8\u6ca1\u4fee",
    "\u6ca1\u4fee\u597d",
    "\u5e94\u8be5\u7528",
    "\u4e0d\u80fd\u8fd9\u6837",
    "\u6ce8\u610f",
    "\u522b\u5fd8\u4e86",
    "\u63d0\u9192",
    *_CORRECTION_KEYWORDS,
)

_SKILL_READS = (
    re.compile(r"meiva\.help\(\s*meiva\.skills\.([\w.]+)"),
    re.compile(r"([\w-]+)/SKILL\.md"),
)


class Subject(NamedTuple):
    agent: str
    alias: int | None
    harness: str
    label_text: str | None


def _says(content: str, keywords: Sequence[str]) -> bool:
    lowered = content.lower()
    return any(keyword in lowered for keyword in keywords)


def _is_human(item: TimelineItemV4) -> bool:
    return item.kind is TimelineItemKind.USER_MESSAGE and item.source in _HUMAN_SOURCES


def _is_inbound(item: TimelineItemV4) -> bool:
    return _is_human(item) or item.note_type in ("peer_message", "scheduled_wake")


def _is_compaction(item: TimelineItemV4) -> bool:
    return item.note_type == "compact_summary" or item.payload.startswith(
        "status:Context compacted"
    )


def _in_window(
    items: Sequence[TimelineItemV4], start: datetime, end: datetime
) -> list[TimelineItemV4]:
    """An item without its own time happened with the one before it."""
    at: datetime | None = None
    kept: list[TimelineItemV4] = []
    for item in items:
        if item.created_at is not None:
            at = datetime.fromisoformat(item.created_at)
        if at is not None and start <= at < end:
            kept.append(item)
    return kept


def skills_read(item: TimelineItemV4) -> list[str]:
    """The skills one tool call read, by name: a suspicion, not proof the agent followed them."""
    if item.meta.tool_name == "Skill":
        try:
            arguments = object_of(json.loads, item.payload)
        except json.JSONDecodeError:
            return []
        name = arguments.get("skill") if is_object_dict(arguments) else None
        return [name.rsplit(":", 1)[-1]] if isinstance(name, str) else []
    return [
        match.group(1).rsplit(".", 1)[-1].replace("_", "-")
        for pattern in _SKILL_READS
        for match in pattern.finditer(item.payload)
    ]


def _ended_in_failure(window: Sequence[TimelineItemV4]) -> bool:
    """Whether the last thing the agent did failed, with no reply after it."""
    for item in reversed(window):
        if item.source == "status:failed":
            return True
        if item.kind is TimelineItemKind.ASSISTANT_MESSAGE:
            return False
        if item.kind is TimelineItemKind.TOOL_CALL_OUTPUT and item.meta.tool_is_error is not None:
            return item.meta.tool_is_error
    return False


def _line(item: TimelineItemV4) -> Line:
    line = Line(
        kind=item.note_type or item.kind, at=item.created_at, text=item.payload[:LINE_CHARS]
    )
    if item.meta.tool_is_error is not None:
        line["tool_is_error"] = item.meta.tool_is_error
    return line


class _Said(NamedTuple):
    """What reached the agent after its task."""

    followups: list[str]
    corrections: list[str]
    peers: list[PeerFeedback]


def _peer_feedback(
    later: Sequence[TimelineItemV4], task: TimelineItemV4 | None
) -> list[PeerFeedback]:
    """Corrective messages from a peer other than the one that gave the task."""
    task_source = None if task is None else task.source
    return [
        PeerFeedback(source=item.source or "", content=item.payload)
        for item in later
        if item.note_type == "peer_message"
        and item.source != task_source
        and _says(item.payload, _PEER_KEYWORDS)
    ]


def _said(window: Sequence[TimelineItemV4], task: TimelineItemV4 | None) -> _Said:
    later = [item for item in window if task is None or item.seq != task.seq]
    human = [item.payload for item in later if _is_human(item)]
    return _Said(
        followups=[text for text in human if not _says(text, _CORRECTION_KEYWORDS)],
        corrections=[text for text in human if _says(text, _CORRECTION_KEYWORDS)],
        peers=_peer_feedback(later, task),
    )


class _Counts(NamedTuple):
    turns: int
    failed_turns: int
    interrupted_turns: int
    tool_failures: int
    compactions: int


def _counts(window: Sequence[TimelineItemV4]) -> _Counts:
    sources = Counter(item.source for item in window)
    return _Counts(
        turns=len({item.turn_id for item in window if item.turn_id}),
        failed_turns=sources["status:failed"],
        interrupted_turns=sources["status:interrupted"],
        tool_failures=sum(1 for item in window if item.meta.tool_is_error),
        compactions=sum(1 for item in window if _is_compaction(item)),
    )


def _skills_touched(window: Sequence[TimelineItemV4]) -> list[str]:
    calls = (item for item in window if item.kind is TimelineItemKind.TOOL_CALL)
    return sorted({name for item in calls for name in skills_read(item)})


def _worked(window: Sequence[TimelineItemV4]) -> bool:
    kinds = (TimelineItemKind.ASSISTANT_MESSAGE, TimelineItemKind.TOOL_CALL)
    return any(item.kind in kinds for item in window)


def build_record(
    subject: Subject, items: Sequence[TimelineItemV4], start: datetime, end: datetime
) -> Record | None:
    window = _in_window(items, start, end)
    if not _worked(window):
        return None
    task = next((item for item in items if _is_inbound(item) and item.payload.strip()), None)
    said, counts = _said(window, task), _counts(window)
    replies = [item.payload for item in window if item.kind is TimelineItemKind.ASSISTANT_MESSAGE]
    body = RecordBody(
        agent=subject.agent,
        alias=subject.alias,
        harness=subject.harness,
        label_text=subject.label_text,
        task_prompt=task.payload if task else "",
        followup_prompts=said.followups,
        corrections=said.corrections,
        peer_feedback=said.peers,
        transcript=[_line(item) for item in window if item.kind is not TimelineItemKind.REASONING],
        final_output=replies[-1] if replies else "",
        skills_touched=_skills_touched(window),
        turns=counts.turns,
        failed_turns=counts.failed_turns,
        interrupted_turns=counts.interrupted_turns,
        tool_failures=counts.tool_failures,
        ended_in_failure=_ended_in_failure(window),
        compactions=counts.compactions,
        unknown_reason=None if task else "no_task",
    )
    return Record(**body, label=label(body))
