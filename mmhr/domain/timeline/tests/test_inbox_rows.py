"""The timeline row of a stored message follows its kind, not its principal or key."""

import pytest

from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.conversation.inbox.quote import (
    HostFileQuote,
    host_chat_payload,
    host_chat_quote,
    quoted_context,
)
from base.api_contracts.conversation.timeline.timeline_v4 import (
    TimelineItemKind,
    TimelineItemStatus,
)
from mmhr.domain.timeline.mapping import inbox_item_write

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


def test_file_quote_round_trips_into_timeline_row_meta_and_prompt_context() -> None:
    quote = HostFileQuote(
        kind="file",
        path="src/app.py",
        text="```python\nx = 1\n```",
        line_range="L10-L12",
        source_item_id="pub:r1",
        via=("docs/index.md",),
    )
    payload_json = host_chat_payload(quote)
    write = inbox_item_write(
        inbox_id=7,
        principal="user:c",
        operation_key="user-send:1",
        kind=InboxKind.USER,
        content="Explain this snippet",
        payload_json=payload_json,
        delivery=InboxDelivery.STEER,
        received_at=None,
        status=TimelineItemStatus.PENDING,
    )
    assert write.meta.quote == quote
    assert host_chat_quote(payload_json) == quote
    prompt = quoted_context("Explain this snippet", host_chat_quote(payload_json))
    assert '"kind": "file"' in prompt
    assert '"path": "src/app.py"' in prompt
    assert '"line_range": "L10-L12"' in prompt
