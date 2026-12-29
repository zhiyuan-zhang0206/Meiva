# meiva:note
# The pacer promises a schedule, not an observable spacing. `reserve` fixes a caller's slot
# before the caller sleeps, so a caller that oversleeps by epsilon starts late and the caller
# behind it keeps the slot it had already reserved: the observed gap shrinks by epsilon while
# the slot never moves. Overshooting can therefore only make a request later than planned,
# never earlier. This proves reserved slots, not minimum gaps between actual network receipts.

from __future__ import annotations

import itertools

import pytest

from base.lm.web.http.pacing import reserve

_INTERVAL = 0.2


# meiva:note
# Step `count` callers through the arithmetic on a clock that advances by exactly each wait,
# plus `overshoot` on the first wait only: one late wake-up, since letting every wait overshoot
# would hide the compression it causes.
def _paced_starts(count: int, *, overshoot: float = 0.0) -> tuple[list[float], list[float]]:
    now = 1_000.0
    next_at = 0.0
    waits: list[float] = []
    starts: list[float] = []
    for _ in range(count):
        slot = reserve(next_at, now, _INTERVAL)
        next_at = slot.next_at
        if slot.wait > 0:
            extra = overshoot if not waits else 0.0
            waits.append(slot.wait)
            now += slot.wait + extra
        starts.append(now)
    return waits, starts


def test_the_pacer_reserves_slots_one_interval_apart() -> None:
    waits, starts = _paced_starts(4)

    assert waits == pytest.approx([0.2, 0.2, 0.2])
    assert starts == sorted(starts)
    assert len(set(starts)) == 4
    assert [later - earlier for earlier, later in itertools.pairwise(starts)] == pytest.approx(
        [0.2, 0.2, 0.2]
    )
