from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from base.lm.harness.antigravity.transcript.parse import ParseState, input_wire, parse_row
from base.lm.harness.antigravity.transcript.parse import wire_id as wire_id
from base.lm.harness.delivery import home_in
from base.lm.harness.session.transcript import stamp_of
from base.lm.harness.session.transcript.entries import (
    Anomaly,
    AnyEntry,
    InputRow,
)
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows

CLI = "Antigravity"


def record_location(environ: Mapping[str, str]) -> str:
    return str(Path(home_in(environ)) / ".gemini/antigravity-cli/brain")


def session_file(environ: Mapping[str, str], conversation_id: str) -> Path | None:
    path = (
        Path(record_location(environ))
        / conversation_id
        / ".system_generated/logs/transcript_full.jsonl"
    )
    return path if path.is_file() else None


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
        found: list[AnyEntry] = []
        for row in rows:
            self._state, entries = parse_row(self._state, row.row, offset=row.offset)
            for entry in entries:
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
