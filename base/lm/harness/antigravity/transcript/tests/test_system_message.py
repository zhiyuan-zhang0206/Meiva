from __future__ import annotations

import pytest

from base.api_contracts.harness.arp.events import HarnessCause
from base.lm.harness.antigravity.acp import UnrecognisedError, classify_system_message


@pytest.mark.parametrize(
    "content",
    [
        (
            "The following is a <SYSTEM_MESSAGE> not actually sent by the user. It is provided by "
            "the system as important information to pay attention to.\n\n"
            "<SYSTEM_MESSAGE>\n"
            "Reminder: work efficiently. In this turn, issue in parallel every independent search, "
            "read and edit or write you need next.\n"
            "</SYSTEM_MESSAGE>"
        ),
        "<SYSTEM_MESSAGE>\nReminder: keep tool calls batched.\n</SYSTEM_MESSAGE>",
        "[Notice] All background commands have been stopped due to server restart.",
        (
            "<SYSTEM_MESSAGE>\n"
            "[Message] timestamp=2026-11-22T00:00:00Z sender=system priority=normal content=ignored\n"
            "</SYSTEM_MESSAGE>"
        ),
        (
            "The following is a <SYSTEM_MESSAGE> not actually sent by the user. It is provided by "
            "the system as important information to pay attention to.\n\n"
            "<SYSTEM_MESSAGE>\n"
            "[plan review due] 30 invocations of the execution model have run since the plan was "
            "handed off.\n"
            "</SYSTEM_MESSAGE>"
        ),
        (
            "<SYSTEM_MESSAGE>\n"
            "[plan review due] The user sent the message above while you were working.\n"
            "</SYSTEM_MESSAGE>"
        ),
    ],
)
def test_known_cli_system_noise_is_ignored(content: str) -> None:
    assert classify_system_message(content) is None


def test_message_envelope_wins_over_quoted_reminder_text() -> None:
    content = (
        "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
        "<SYSTEM_MESSAGE>\n"
        "[Message] timestamp=2026-11-22T00:00:00Z sender=child-conv priority=HIGH "
        "content=Saw <SYSTEM_MESSAGE>Reminder: work efficiently</SYSTEM_MESSAGE> in output\n"
        "</SYSTEM_MESSAGE>"
    )
    notice = classify_system_message(content)
    assert notice is not None
    assert notice.sender == "child-conv"
    assert notice.cause is HarnessCause.BACKGROUND_TASK
    assert "Saw" in notice.text


def test_unwrapped_message_envelope_quoting_reminder_is_not_swallowed() -> None:
    content = (
        "[Message] timestamp=2026-11-22T00:00:00Z sender=child-conv priority=HIGH "
        "content=Quoted <SYSTEM_MESSAGE>\nReminder: work efficiently.\n</SYSTEM_MESSAGE>"
    )
    notice = classify_system_message(content)
    assert notice is not None
    assert notice.sender == "child-conv"
    assert notice.cause is HarnessCause.BACKGROUND_TASK
    assert "Reminder: work efficiently." in notice.text


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "Background command is still running after 300s: python train.py",
            HarnessCause.BACKGROUND_TASK,
        ),
        (
            'Task id "conv-1/task-12" finished with result:\nDone',
            HarnessCause.BACKGROUND_TASK,
        ),
        (
            "Check background job status",
            HarnessCause.SCHEDULED_WAKE,
        ),
    ],
)
def test_task_sender_classifies_background_command_progress_separately_from_timers(
    body: str, expected: HarnessCause
) -> None:
    content = (
        "<SYSTEM_MESSAGE>\n"
        f"[Message] timestamp=2026-11-29T07:44:25Z sender=conv-1/task-12 "
        f"priority=MESSAGE_PRIORITY_HIGH content={body}\n"
        "</SYSTEM_MESSAGE>"
    )
    notice = classify_system_message(content)
    assert notice is not None
    assert notice.sender == "conv-1/task-12"
    assert notice.cause is expected


@pytest.mark.parametrize(
    "content",
    [
        "DO_NOT_LOG_SYNTHETIC_BODY",
        "<SYSTEM_MESSAGE>\nUnknown CLI frame without envelope\n</SYSTEM_MESSAGE>",
        "<SYSTEM_MESSAGE>\nReminder:\n</SYSTEM_MESSAGE>",
        "<SYSTEM_MESSAGE>\nReminder:   \n</SYSTEM_MESSAGE>",
        (
            "<SYSTEM_MESSAGE>\nUnknownNewDirective: action\n</SYSTEM_MESSAGE>\n\n"
            "<SYSTEM_MESSAGE>\nReminder: work efficiently.\n</SYSTEM_MESSAGE>"
        ),
        (
            "<SYSTEM_MESSAGE>\nReminder:\n</SYSTEM_MESSAGE>\n"
            "<SYSTEM_MESSAGE>\nUnknownNewDirective: action\n</SYSTEM_MESSAGE>"
        ),
        (
            "<SYSTEM_MESSAGE>\nReminder: work efficiently.\n</SYSTEM_MESSAGE>\n"
            "<SYSTEM_MESSAGE>\nUnknownNewDirective: action\n</SYSTEM_MESSAGE>"
        ),
        "<SYSTEM_MESSAGE>Reminder: <SYSTEM_MESSAGE>nested</SYSTEM_MESSAGE>",
    ],
)
def test_unknown_system_messages_still_raise(content: str) -> None:
    with pytest.raises(UnrecognisedError):
        classify_system_message(content)


def test_truncated_message_envelope_is_recovered_unless_exact() -> None:
    content = (
        "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
        "<SYSTEM_MESSAGE>\n"
        "[Message] timestamp=2026-12-16T17:32:39Z sender=00000000-0000-4000-9000-00000000f023 "
        "priority=MESSAGE_PRIORITY_HIGH content=Read-only summary\n<truncated 12154 bytes>"
    )
    notice = classify_system_message(content)
    assert notice is not None
    assert notice.sender == "00000000-0000-4000-9000-00000000f023"
    assert notice.cause is HarnessCause.BACKGROUND_TASK
    assert "Read-only summary" in notice.text
    assert not notice.is_task_sender
    task_notice = classify_system_message(
        "[Message] timestamp=2026-12-16T17:32:39Z sender=conv-1/task-12 "
        'priority=MESSAGE_PRIORITY_HIGH content=Task id "conv-1/task-12" finished with result:\nDone'
    )
    assert task_notice is not None and task_notice.is_task_sender
    with pytest.raises(UnrecognisedError):
        _ = classify_system_message(content, exact_envelope=True)
