from __future__ import annotations

from datetime import UTC, datetime

from base.agents.runtime_events.timing import BlockIdentity
from services.agent_runner.agent_host.timeline.live_tracker import LiveBlockTracker


def test_live_block_tracker_retires_unassigned_sealed_blocks_and_blocks_late_acp_drafts() -> None:
    now = datetime(2026, 12, 7, 4, 10, 0, tzinfo=UTC)
    emitted: list[str] = []
    tracker = LiveBlockTracker(
        agent_id=2697,
        epoch=1,
        context_id="ctx-1",
        turn_id="turn-1",
        turn_started_at=now,
    )

    assert tracker.emit(
        "blk-existing", "tool_call", "cmd", replace=True, done=True, now=now, enqueue=emitted.append
    )
    tracker.retire_sealed(
        (
            BlockIdentity("", "tool_call", "blk-existing"),
            BlockIdentity("", "tool_call", "blk-late-acp"),
        )
    )
    assert tracker.snapshot().blocks == ()

    assert not tracker.emit(
        "blk-late-acp", "tool_call", "cmd", replace=True, done=True, now=now, enqueue=emitted.append
    )
    assert tracker.snapshot().blocks == ()
