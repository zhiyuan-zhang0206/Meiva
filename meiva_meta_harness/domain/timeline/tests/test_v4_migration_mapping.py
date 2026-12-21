from __future__ import annotations

import pytest

from base.api_contracts.conversation.timeline_v4 import TimelineItemKind
from meiva_meta_harness.domain.timeline.v4_migration_mapping import classify_inbox
from meiva_meta_harness.domain.timeline.v4_migration_types import InboxRow, MigrationError


def _inbox_row(*, principal: str, kind: str = "chat") -> InboxRow:
    return InboxRow(
        inbox_id=1,
        operation_id="op1",
        principal=principal,
        kind=kind,
        content="scheduled tick",
        payload_json=None,
        delivery="queue",
        received_at="2026-12-21T07:00:00+00:00",
    )


def test_classify_inbox_accepts_machine_schedule_principal() -> None:
    result = classify_inbox(_inbox_row(principal="machine-schedule:office-mini", kind="chat"))
    assert result == (
        TimelineItemKind.SYSTEM_NOTE,
        "platform_notice",
        None,
        "machine-schedule:office-mini",
        False,
    )


def test_classify_inbox_rejects_unrecognized_principal() -> None:
    with pytest.raises(MigrationError, match="Unrecognized host_inbox principal"):
        _ = classify_inbox(_inbox_row(principal="bogus:office-mini", kind="chat"))
