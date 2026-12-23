from __future__ import annotations

import pytest

from base.lm.harness.session.transcript.drafts import DraftKind, TimelineDraft
from base.lm.harness.session.transcript.entries import Order, ToolStatus
from meiva_meta_harness.agent_host.history.transcript_timeline.items import (
    ReplyPolicy,
    format_tool_use,
    item_of,
)
from meiva_meta_harness.domain.timeline.mapping import timeline_item_write_from_item


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (ToolStatus.OK, False),
        (ToolStatus.ERROR, True),
        (ToolStatus.DENIED, True),
        (ToolStatus.ABORTED, True),
        (ToolStatus.BACKGROUND, None),
    ],
)
def test_a_tool_output_carries_whether_its_call_failed(
    status: ToolStatus, expected: bool | None
) -> None:
    item = item_of(
        TimelineDraft(
            key="k",
            kind=DraftKind.TOOL_CALL_OUTPUT,
            payload="out",
            order=Order(0),
            record="",
            turn=None,
            tool_status=status,
        ),
        {},
        non_human=False,
        policy=ReplyPolicy(explicit_visibility=True, delivery_mode=None),
        render_tool=format_tool_use,
    )

    assert item.tool_is_error is expected
    assert timeline_item_write_from_item(item, item_id="i").meta.tool_is_error is expected
