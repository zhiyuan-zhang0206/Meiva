# meiva:note
# What the reader says about a row it cannot use is said once for each kind by the process, whatever number of parsers
# the process builds: a page is read again on every poll and each read has a parser of its own.
# meiva:link base/lm/harness/docs/transcript-projection.md

from __future__ import annotations

from base.lm.harness.claude.transcript.window import EntryParser
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records


def _row(row_type: str, offset: int) -> FileRow:
    return FileRow(
        offset,
        offset + 1,
        {"type": row_type, "uuid": f"u-{offset}", "timestamp": "2026-11-18T00:00:00Z"},
    )


def test_a_kind_the_reader_does_not_know_is_said_once_by_the_process_not_once_by_every_parser(
    loguru_records: LogRecords,
) -> None:
    unread = UnreadRows()
    for poll in range(3):
        _ = EntryParser(unread).entries([_row("mystery-row", poll)])
    _ = EntryParser(unread).entries([_row("other-mystery-row", 9)])
    said = loguru_records.extras(event="harness_record_row_unread")
    assert sorted(str(extra["detail"]) for extra in said) == ["mystery-row", "other-mystery-row"]
    assert {extra["cli"] for extra in said} == {"Claude Code"}


def test_known_context_attachments_emit_no_anomaly_or_unread_warning(
    loguru_records: LogRecords,
) -> None:
    rows = [
        FileRow(
            0,
            1,
            {
                "type": "attachment",
                "uuid": "u-att-1",
                "timestamp": "2026-12-24T00:00:00Z",
                "attachment": {
                    "type": "critical_system_reminder",
                    "content": "synthetic reminder",
                    "onlyAsSystemMessage": True,
                },
            },
        ),
        FileRow(
            1,
            2,
            {
                "type": "attachment",
                "uuid": "u-att-2",
                "timestamp": "2026-12-24T00:00:01Z",
                "attachment": {
                    "type": "invoked_skills",
                    "skills": [],
                },
            },
        ),
    ]
    entries = EntryParser(UnreadRows()).entries(rows)
    assert entries == ()
    assert loguru_records.extras(event="harness_record_row_unread") == []
