from __future__ import annotations

from base.native_process.background_work import BackgroundItem, BackgroundKind


def test_background_item_liveness_fields_default_and_preserve_values() -> None:
    legacy = BackgroundItem(BackgroundKind.AGENT, "worker")
    assert legacy.working is False
    assert legacy.has_live_schedule is False
    assert legacy.has_live_background is False
    assert legacy.active_descendants_count == 0

    explicit = BackgroundItem(
        BackgroundKind.AGENT,
        "worker",
        until=100.0,
        item_id="w-1",
        started_at=50.0,
        active_workers_count=2,
        scheduled_at=90.0,
        working=True,
        has_live_schedule=True,
        has_live_background=True,
        active_descendants_count=4,
    )
    assert explicit.working is True
    assert explicit.has_live_schedule is True
    assert explicit.has_live_background is True
    assert explicit.active_descendants_count == 4
