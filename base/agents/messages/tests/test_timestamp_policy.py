from datetime import UTC, datetime

import pytest

from base.agents.messages.envelope import wrap_inbound
from base.agents.messages.timestamp_policy import TimestampPolicy, TimestampSource
from base.clock import Clock, ClockConfig
from base.clock.tests.manual_timers import ManualTimers


def test_one_source_mints_fresh_policies_without_changing_a_previous_units_instant() -> None:
    timers = ManualTimers(wall_start=datetime(2026, 10, 10, 12, tzinfo=UTC))
    source = TimestampSource(
        clock=Clock(ClockConfig("Asia/Tokyo", "Asia/Tokyo"), timers=timers, now=timers.now),
        timestamps_enabled=True,
    )
    first = source.policy()
    timers.advance(60)
    second = source.policy()

    assert first.now_stamp() == "[2026-10-10 Sat 21:00:00]"
    assert second.now_stamp() == "[2026-10-10 Sat 21:01:00]"
    assert wrap_inbound("body", "agent:7", inputs=first) == (
        "<system_note>\nPeer message from agent #7 [2026-10-10 Sat 21:00:00]:\n\nbody\n</system_note>"
    )


@pytest.mark.parametrize("source", ["user", "agent:7", "shell:3"])
def test_every_meiva_inbox_source_keeps_an_exact_body_boundary(source: str) -> None:
    from base.agents.messages.envelope import inbound_body, inbound_head

    at = datetime(2026, 11, 14, 8, 5, 51, tzinfo=UTC)
    inputs = TimestampPolicy(True, "Asia/Shanghai", at)
    body = "[2026-11-14 Sat 16:05:51] literal first paragraph\n\nSecond paragraph <system_note>literal</system_note>."
    head = inbound_head(source, inputs=inputs, created_at=at)
    wrapped = wrap_inbound(body, source, inputs=inputs, created_at=at)
    assert "[2026-11-14 Sat 16:05:51]" in head
    assert inbound_body(wrapped, source=source, body_start=len(head)) == body
