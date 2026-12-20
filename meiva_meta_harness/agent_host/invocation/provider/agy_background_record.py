"""Validate an Antigravity background notice and its completed planner rows."""

from collections.abc import Sequence

from meiva_meta_harness.harness.antigravity.mapping import BackgroundNotice
from meiva_meta_harness.harness.session.evidence.record import RecordRow
from meiva_meta_harness.harness.session.transcript.record_file import MAX_BLOCK_BYTES


def background_planners(
    rows: Sequence[RecordRow], offsets: tuple[int, ...]
) -> tuple[RecordRow, ...]:
    if (
        not rows
        or not offsets
        or rows[-1].offset != offsets[-1]
        or rows[-1].end - rows[0].offset > MAX_BLOCK_BYTES
        or BackgroundNotice.from_record(dict(rows[0].fields), rows[0].offset) is None
    ):
        return ()
    planners = tuple(
        row
        for row in rows
        if (row.fields.get("type"), row.fields.get("source"), row.fields.get("status"))
        == ("PLANNER_RESPONSE", "MODEL", "DONE")
    )
    if (
        tuple(row.offset for row in planners) != offsets
        or not isinstance(text := rows[-1].fields.get("content"), str)
        or not text.strip()
        or rows[-1].fields.get("tool_calls")
    ):
        return ()
    return planners
