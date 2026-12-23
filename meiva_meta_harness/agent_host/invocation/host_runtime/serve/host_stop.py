"""The time a stopping Host has for its lanes to close their sessions."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from uuid import UUID

from base.log import logger
from base.native_process.stop_timing import STOP_UNIT_GRACE_S

# meiva:note
# launchd kills the Host `STOP_UNIT_GRACE_S` (30 s) after it asked it to stop, and then nobody reads
# the records or tells the Agents what was cut off. So every step of a stop shares one deadline
# below that, counted from the stop signal and the same for all lanes. The 5 s that remain are for
# the listeners and for leaving the process.
LANES_END_S = STOP_UNIT_GRACE_S - 5.0
# A harness that has not ended by then is killed. Everything that waits for it goes on, and has 7 s
# to read the record for the last time and write the note. It is later than the longest wait for an
# interrupt (`INTERRUPT_SETTLE_SECONDS`, 15 s), so a harness that ignores one is still asked to
# close before it is killed.
HARNESS_KILL_S = LANES_END_S - 7.0
# A cancelled lane only unwinds. What does not even do that ends with the process.
_UNWIND_S = 1.0


@dataclass(frozen=True, slots=True)
class StopTiming:
    """Seconds after the stop signal."""

    kill_s: float = HARNESS_KILL_S
    end_s: float = LANES_END_S

    def __post_init__(self) -> None:
        if not 0 < self.kill_s < self.end_s < float("inf"):
            raise ValueError("A stopping Host kills a harness before it gives its lane up")


async def run_until_stopped(
    agent: UUID,
    work: Coroutine[object, object, None],
    stop: asyncio.Event,
    timing: StopTiming,
    *,
    end: Callable[[float], None],
    kill: Callable[[UUID], Awaitable[None]],
) -> None:
    """Run a lane until it is over or the Host stops, and then see that it ends in time.

    `end` tells the lane to end, and when its harness will be killed. Being cancelled is a stop."""
    now = asyncio.get_running_loop().time
    lane, stopping = asyncio.ensure_future(work), asyncio.ensure_future(stop.wait())
    killing: asyncio.Future[None] | None = None
    try:
        _ = await asyncio.wait({lane, stopping}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        began = now()
        _ = stopping.cancel()
        end(began + timing.kill_s)
        try:
            _ = await asyncio.wait({lane}, timeout=timing.kill_s)
            if not lane.done():
                logger.warning("Agent {} still has a session as the Host stops; killing it", agent)
                killing = asyncio.ensure_future(kill(agent))
                _ = await asyncio.wait({lane}, timeout=max(0.0, began + timing.end_s - now()))
        finally:
            if killing is not None:
                _ = killing.cancel()
            if not lane.done():
                # The cause of the stop is recorded; the next Host settles the rest.
                logger.warning("Agent {} is left to the next Host", agent)
                _ = lane.cancel()
                _ = await asyncio.wait({lane}, timeout=_UNWIND_S)
    if lane.done() and not lane.cancelled():
        lane.result()
