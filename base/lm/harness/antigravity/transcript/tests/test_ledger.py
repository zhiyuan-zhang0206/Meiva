from __future__ import annotations

from base.lm.harness.antigravity.transcript import agy_ledger, wire_id
from base.lm.harness.antigravity.transcript.text import ROW_KEY
from base.lm.harness.session.transcript.projection import LedgerStatus
from base.lm.harness.session.transcript.record_file import FileRow

_STAMP = "2026-12-25T09:00:00Z"


def _rows(payloads: list[dict[str, object]]) -> tuple[FileRow, ...]:
    rows: list[FileRow] = []
    offset = 0
    for index, payload in enumerate(payloads):
        row = {"step_index": index, "created_at": _STAMP, **payload}
        end = offset + 100
        rows.append(FileRow(offset, end, row))
        offset = end
    return tuple(rows)


def _user(key: str, text: str = "run check") -> dict[str, object]:
    return {
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "status": "DONE",
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
        ROW_KEY: key,
    }


def _planner(
    content: str = "",
    *,
    status: str = "DONE",
    tool_calls: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": status,
        "content": content,
    }
    if tool_calls is not None:
        row["tool_calls"] = tool_calls
    return row


def _tool_result(content: str = "ok") -> dict[str, object]:
    return {
        "type": "GENERIC",
        "source": "MODEL",
        "status": "DONE",
        "content": content,
    }


def _error(message: str) -> dict[str, object]:
    return {
        "type": "ERROR_MESSAGE",
        "source": "SYSTEM",
        "status": "DONE",
        "error": message,
    }


def _system_notice() -> dict[str, object]:
    return {
        "type": "SYSTEM_MESSAGE",
        "source": "SYSTEM",
        "status": "DONE",
        "content": (
            "<SYSTEM_MESSAGE>\n"
            "[Message] timestamp=2026-12-25T09:01:00Z sender=bg/task-1 priority=normal "
            'content=Task id "bg/task-1" finished with result: Command exited with code 0.\n'
            "</SYSTEM_MESSAGE>"
        ),
    }


def test_transient_error_message_followed_by_done_planner_completes() -> None:
    rows = _rows(
        [
            _user("in-1"),
            _planner(tool_calls=[{"name": "run_command", "args": {"CommandLine": "echo ok"}}]),
            _tool_result("ok"),
            _error("API error (attempt 1): request failed: connection reset by peer"),
            _planner("done after retry"),
        ]
    )

    (turn,) = agy_ledger(rows, ("in-1",))

    assert turn.turn.status is LedgerStatus.COMPLETED
    assert turn.failure_detail is None
    assert turn.pending_failure is False
    assert turn.planner_offsets == (rows[1].offset, rows[4].offset)


def test_failed_planner_then_error_message_then_done_planner_completes() -> None:
    rows = _rows(
        [
            _user("in-1"),
            _planner(status="ERROR"),
            _error("API error (attempt 1): stream idle timeout (5m0s): context deadline exceeded"),
            _planner("MEIVA_DISPLAY_TO_USER\nrecovered reply"),
        ]
    )

    (turn,) = agy_ledger(rows, ("in-1",))

    assert turn.turn.status is LedgerStatus.COMPLETED
    assert turn.failure_detail is None
    assert turn.pending_failure is False
    assert turn.planner_offsets == (rows[3].offset,)


def test_repeated_error_messages_flush_last_error_on_next_user_input() -> None:
    rows = _rows(
        [
            _user("in-1", "first"),
            _error("API error (attempt 1): connection reset"),
            _error("API error (attempt 2): connection reset"),
            _error("API error (attempt 8): connection reset"),
            _user("in-2", "second"),
            _planner("second reply"),
        ]
    )

    first, second = agy_ledger(rows, ("in-1", "in-2"))

    assert first.turn.status is LedgerStatus.FAILED
    assert first.failure_detail == "API error (attempt 8): connection reset"
    assert first.pending_failure is False
    assert first.turn.inputs == ("in-1",)
    assert first.steered_offsets == ()
    assert second.turn.status is LedgerStatus.COMPLETED
    assert second.turn.inputs == ("in-2",)
    assert wire_id("in-2") != wire_id("in-1")


def test_pending_failure_flushes_on_next_system_message() -> None:
    rows = _rows(
        [
            _user("in-1"),
            _error("Individual quota reached."),
            _system_notice(),
            _planner("background reply"),
        ]
    )

    first, second = agy_ledger(rows, ("in-1",))

    assert first.turn.status is LedgerStatus.FAILED
    assert first.failure_detail == "Individual quota reached."
    assert first.pending_failure is False
    assert second.turn.status is LedgerStatus.COMPLETED


def test_trailing_error_message_stays_open_with_pending_failure() -> None:
    rows = _rows(
        [
            _user("in-1"),
            _error("API error (attempt 1): temporary outage"),
        ]
    )

    (turn,) = agy_ledger(rows, ("in-1",))

    assert turn.turn.status is LedgerStatus.OPEN
    assert turn.pending_failure is True
    assert turn.failure_detail == "API error (attempt 1): temporary outage"


def test_trailing_failed_planner_without_error_message_stays_open_with_pending_failure() -> None:
    rows = _rows(
        [
            _user("in-1"),
            _planner(status="ERROR"),
        ]
    )

    (turn,) = agy_ledger(rows, ("in-1",))

    assert turn.turn.status is LedgerStatus.OPEN
    assert turn.pending_failure is True
    assert turn.failure_detail == "Antigravity PLANNER_RESPONSE ended with status ERROR"
    assert turn.planner_offsets == ()


def test_error_after_recovery_tool_call_flushes_latest_error() -> None:
    rows = _rows(
        [
            _user("in-1"),
            _error("API error (attempt 1): transient"),
            _planner(tool_calls=[{"name": "run_command", "args": {"CommandLine": "echo retry"}}]),
            _tool_result("retry"),
            _error("API error (attempt 2): fatal"),
            _user("in-2", "follow up"),
            _planner("recovered"),
        ]
    )

    first, second = agy_ledger(rows, ("in-1", "in-2"))

    assert first.turn.status is LedgerStatus.FAILED
    assert first.failure_detail == "API error (attempt 2): fatal"
    assert first.pending_failure is False
    assert first.steered_offsets == ()
    assert second.turn.status is LedgerStatus.COMPLETED


def test_stray_error_after_completed_turn_does_not_reopen_or_flip_status() -> None:
    rows = _rows(
        [
            _user("in-1"),
            _planner("all done"),
            _error("late stray error"),
        ]
    )

    (turn,) = agy_ledger(rows, ("in-1",))

    assert turn.turn.status is LedgerStatus.COMPLETED
    assert turn.pending_failure is False
    assert turn.failure_detail is None


def test_malformed_error_message_without_error_text_marks_pending_failure() -> None:
    rows = _rows(
        [
            _user("in-1"),
            {"type": "ERROR_MESSAGE", "source": "SYSTEM", "status": "DONE", "error": ""},
        ]
    )

    (turn,) = agy_ledger(rows, ("in-1",))

    assert turn.turn.status is LedgerStatus.OPEN
    assert turn.pending_failure is True
    assert turn.failure_detail == "Antigravity ERROR_MESSAGE without error text (status=DONE)"


def test_background_turn_failed_planner_then_error_then_done_excludes_failed_planner() -> None:
    rows = _rows(
        [
            _system_notice(),
            _planner(status="ERROR"),
            _error("API error (attempt 1): stream idle timeout"),
            _planner("background done"),
        ]
    )

    (turn,) = agy_ledger(rows, ())

    assert turn.turn.status is LedgerStatus.COMPLETED
    assert turn.pending_failure is False
    assert turn.failure_detail is None
    assert turn.planner_offsets == (rows[3].offset,)


def test_background_turn_blank_intermediate_planner_does_not_close_turn_early() -> None:
    rows = _rows(
        [
            _system_notice(),
            _planner(""),
            _planner("background done"),
        ]
    )

    (turn,) = agy_ledger(rows, ())

    assert turn.turn.status is LedgerStatus.COMPLETED
    assert turn.planner_offsets == (rows[1].offset, rows[2].offset)
    assert turn.end == rows[2].end
