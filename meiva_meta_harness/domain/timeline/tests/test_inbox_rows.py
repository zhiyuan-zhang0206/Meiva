"""The timeline row of a stored message follows its kind, not its principal or key."""

import pytest

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline_v4 import TimelineItemKind
from meiva_meta_harness.domain.timeline.mapping import inbox_item_write

_NOTE = TimelineItemKind.SYSTEM_NOTE
_AGENT = "agent:0190a000-0000-7000-8000-000000000002"


@pytest.mark.parametrize(
    ("kind", "principal", "row"),
    [
        (InboxKind.USER, "user:c", (TimelineItemKind.USER_MESSAGE, None, "user")),
        (InboxKind.PEER, _AGENT, (_NOTE, "peer_message", _AGENT)),
    ],
)
def test_a_stored_message_becomes_the_timeline_row_of_its_kind(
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
    )

    assert (write.kind, write.note_type, write.source) == row
