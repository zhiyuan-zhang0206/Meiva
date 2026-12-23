"""Run a step of a move as the Host's own work, whatever happens to the request that asked."""

import asyncio
import logging
from collections.abc import Callable, Coroutine
from functools import partial
from typing import Never

_log = logging.getLogger(__name__)


async def run_to_end[T](
    tasks: asyncio.TaskGroup, stop: asyncio.Event, work: Coroutine[object, object, T]
) -> T:
    """The result of `work`. Cancelling the caller does not cancel it; the Host stopping does."""

    async def guarded() -> Callable[[], T]:
        job = asyncio.create_task(work)
        halt = asyncio.create_task(stop.wait())
        try:
            _ = await asyncio.wait((job, halt), return_when=asyncio.FIRST_COMPLETED)
            if not job.done():
                _ = job.cancel()
                _ = await asyncio.wait((job,))
            if job.cancelled():
                return partial(_raise, ConnectionAbortedError("this Host is stopping"))
            result = job.result()
            return lambda: result
        except Exception as error:
            # An error that left a task would end the whole Host; the caller may be gone.
            _log.warning("A move step failed: %s", error)
            return partial(_raise, error)
        finally:
            _ = halt.cancel()

    outcome = await asyncio.shield(tasks.create_task(guarded()))
    return outcome()


def _raise(error: Exception) -> Never:
    raise error
