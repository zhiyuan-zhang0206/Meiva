"""What an inbox message is, decided once when it is stored."""

from __future__ import annotations

from enum import StrEnum
from typing import Final


class InboxKind(StrEnum):
    """The producer of a message names its kind; delivery and the timeline only read it."""

    USER = "user"
    QUESTION_ANSWER = "question_answer"
    PEER = "peer"
    SCHEDULE = "schedule"
    BACKGROUND_TASK = "background_task"
    REPLY_VISIBILITY = "reply_visibility"
    SYSTEM_NOTICE = "system_notice"
    HARNESS_HANDOFF = "harness_handoff"
    # A stored row of a removed message type: kept, never delivered, never accepted again.
    RETIRED = "retired"


# Read by the Agent as input of its next turn. A harness handoff opens a turn by its own route.
DELIVERABLE_INBOX_KINDS: Final[frozenset[InboxKind]] = frozenset(InboxKind) - {
    InboxKind.HARNESS_HANDOFF,
    InboxKind.RETIRED,
}
