"""The time a stopping Host has, and the end of a lane within it."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from uuid import UUID

from base.log import logger
from base.native_process.stop_timing import STOP_UNIT_GRACE_S

# meiva:note
# launchd kills the Host `STOP_UNIT_GRACE_S` (30 s) after it asked it to stop. The Host leaves by
# itself before that, whatever still runs: it writes its log to the end and says that work was left.
# `deploy_tools/composition/host_runtime.py` is the one place that does so, so nothing else that a
# stop waits for needs a limit of its own. The 5 s are for a busy machine.
HOST_EXIT_S = STOP_UNIT_GRACE_S - 5.0
# A harness that has not ended by then is killed. Everything that waits for it goes on, and has 7 s
# to read the record for the last time and write the note. It is later than the longest wait for an
# interrupt (`INTERRUPT_SETTLE_SECONDS`, 15 s), so a harness that ignores one is still asked to
# close before it is killed.
HARNESS_KILL_S = HOST_EXIT_S - 7.0


async def serve_until(stop: asyncio.Event) -> None:
    """Wait for the end of the Host. One that fails has the same time to end as one told to stop."""
    try:
        _ = await stop.wait()
    finally:
        stop.set()


async def run_until_stopped(
    agent: UUID,
    work: Coroutine[object, object, None],
    stop: asyncio.Event,
    kill_after_s: float,
    *,
    end: Callable[[float], None],
    kill: Callable[[UUID], Awaitable[None]],
) -> None:
    """Run a lane until it is over or the Host stops; then its harness has `kill_after_s` to end.

    `end` tells the lane to end, and when its harness will be killed. Being cancelled is a stop."""
    lane, stopping = asyncio.ensure_future(work), asyncio.ensure_future(stop.wait())
    try:
        _ = await asyncio.wait({lane, stopping}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        _ = stopping.cancel()
        end(asyncio.get_running_loop().time() + kill_after_s)
        try:
            _ = await asyncio.wait({lane}, timeout=kill_after_s)
            if not lane.done():
                logger.warning("Agent {} still has a session as the Host stops; killing it", agent)
                killing = asyncio.ensure_future(kill(agent))
                _ = await asyncio.wait({lane})
                _ = killing.cancel()
        finally:
            _ = lane.cancel()
    if not lane.cancelled():
        lane.result()
