from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from base.lm.harness.antigravity.acp import UnrecognisedError, classify_system_message
from base.lm.harness.antigravity.transcript.parse import (
    ParseState,
    input_wire,
    parse_row,
    parse_rows,
)
from base.lm.harness.antigravity.transcript.parse import wire_id as wire_id
from base.lm.harness.antigravity.transcript.paths import record_paths
from base.lm.harness.session.transcript import RawRow, stamp_of
from base.lm.harness.session.transcript.entries import (
    Anomaly,
    AnyEntry,
    Compaction,
    HumanInput,
    InputRow,
)
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows

CLI = "Antigravity"


def session_file(record_root: Path, session_id: str) -> Path | None:
    full, _ = record_paths(record_root, session_id)
    return full if full.is_file() else None


def standing_context_entry(row: FileRow) -> tuple[int, Compaction | HumanInput] | None:
    # Checkpoints and user inputs share their native step index across both transcript views.
    step = row.row.get("step_index")
    if type(step) is not int or step < 0 or row.row.get("type") not in ("CHECKPOINT", "USER_INPUT"):
        return None
    _, entries = parse_row(ParseState(), row.row, offset=row.offset)
    return next(
        ((step, entry) for entry in entries if isinstance(entry, (Compaction, HumanInput))), None
    )


# meiva:note
# File offsets are identities; step_index can repeat or go backwards. Results follow calls in file order,
# including through intervening task notices. When step_index falls within the current planner's tool_calls
# span, match that exact call slot; when step_index predates the current planner (late background task update),
# resolve against cached earlier steps instead of consuming a current call slot.
# The old event writer is not a fallback for a row this reader cannot recognise. A row it cannot use is reported once
# per kind by the `UnreadRows` of the process that reads.
class EntryParser:
    pending_calls = False

    def __init__(self, unread: UnreadRows) -> None:
        self._state = ParseState()
        self._unread = unread

    def entries(self, rows: Sequence[FileRow]) -> tuple[AnyEntry, ...]:
        # meiva:note
        # The window has not reached the call yet. Keep its output visible while the common
        # window reader looks back for context; a whole record never starts with a result.
        self._state, parsed = parse_rows(
            self._state, (RawRow(row.offset, row.end, row.row) for row in rows)
        )
        found: list[AnyEntry] = []
        for entry in parsed:
            if isinstance(entry, Anomaly):
                self._unread.report(CLI, entry)
            else:
                found.append(entry)
        return tuple(found)


# meiva:note
# Antigravity's PLANNER_RESPONSE.created_at is the step start; advance Reasoning.at by
# thinkingDuration when known so committed reasoning items uniformly carry their
# completion time (`start = created_at - reasoning_ms`, `end = created_at`).
def input_wire_ids(rows: Sequence[FileRow]) -> dict[str, InputRow]:
    return {
        wire: InputRow(stamp)
        for r in rows
        if r.row.get("type") == "USER_INPUT"
        and (wire := input_wire(r.row)) is not None
        and (stamp := stamp_of(r.row.get("created_at"))) is not None
    }


def desktop_input_id(row: FileRow) -> str | None:
    """An app-issued ID carried directly by a full-record input row."""
    if row.row.get("type") != "USER_INPUT" or row.row.get("status") != "DONE":
        return None
    value = row.row.get("clientMessageId")
    return value if isinstance(value, str) and value else None


def system_message_subagent(row: FileRow) -> str | None:
    """Return the child conversation ID when a completed SYSTEM_MESSAGE row comes from a sub-agent."""
    if row.row.get("type") != "SYSTEM_MESSAGE" or row.row.get("status") != "DONE":
        return None
    content = row.row.get("content")
    if not isinstance(content, str):
        return None
    try:
        notice = classify_system_message(content)
    except UnrecognisedError:
        return None
    if notice is None or notice.is_task_sender:
        return None
    return notice.sender


def desktop_final(row: FileRow) -> str | None:
    """The text of a completed foreground planner row with no further tool calls."""
    value = row.row.get("content")
    if (
        row.row.get("type") == "PLANNER_RESPONSE"
        and row.row.get("status") == "DONE"
        and row.row.get("tool_calls") == []
        and isinstance(value, str)
    ):
        return value
    return None
