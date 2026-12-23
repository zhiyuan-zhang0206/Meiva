from __future__ import annotations

import time

from base.lm.harness.session import (
    BackgroundItem,
    BackgroundKind,
    BackgroundWork,
)

NOW = time.time()


def _item(
    kind: BackgroundKind = BackgroundKind.CRON,
    text: str = "cron `* * * * *`: ping",
    *,
    until: float | None = None,
) -> BackgroundItem:
    return BackgroundItem(kind, text, until)


def test_an_item_stops_counting_after_its_until_and_none_never_ends() -> None:
    assert _item(until=None).pending_at(10**12)
    assert _item(until=NOW + 5).pending_at(NOW)
    assert not _item(until=NOW - 1).pending_at(NOW)
    work = BackgroundWork((_item(until=NOW - 1), _item(until=None)))
    assert len(work.pending_at(NOW).items) == 1
