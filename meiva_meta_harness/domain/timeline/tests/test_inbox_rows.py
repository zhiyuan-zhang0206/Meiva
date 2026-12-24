"""The timeline row of a stored message follows its kind, not its principal or key."""

import pytest

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline_v4 import TimelineItemKind, TimelineItemStatus
from meiva_meta_harness.domain.timeline.mapping import inbox_item_write

_NOTE = TimelineItemKind.SYSTEM_NOTE
_AGENT = "agent:0190a000-0000-7000-8000-000000000002"


@pytest.mark.parametrize(
    ("kind", "principal", "row"),
    [
        (InboxKind.USER, "user:c", (TimelineItemKind.USER_MESSAGE, None, "user")),
        (InboxKind.QUESTION_ANSWER, "user:c", (_NOTE, "question_answer", "reply")),
        (InboxKind.PEER, _AGENT, (_NOTE, "peer_message", _AGENT)),
        (InboxKind.SCHEDULE, _AGENT, (_NOTE, "scheduled_wake", _AGENT)),
        (InboxKind.BACKGROUND_TASK, "system", (_NOTE, "background_task", "background_task")),
        (InboxKind.REPLY_VISIBILITY, "system", (_NOTE, "platform_notice", "reply_visibility")),
        (InboxKind.SYSTEM_NOTICE, "system", (_NOTE, "platform_notice", "system")),
        (InboxKind.HARNESS_HANDOFF, "system", (_NOTE, "platform_notice", "harness_handoff")),
    ],
)
def test_each_kind_has_one_timeline_row(
    kind: InboxKind, principal: str, row: tuple[TimelineItemKind, str | None, str]
) -> None:
    write = inbox_item_write(
        inbox_id=1,
        principal=principal,
        operation_key="key",
        kind=kind,
        content="text",
        payload_json=None,
        delivery=InboxDelivery.STEER,
        received_at=None,
        status=TimelineItemStatus.PENDING,
    )

    assert (write.kind, write.note_type, write.source) == row
