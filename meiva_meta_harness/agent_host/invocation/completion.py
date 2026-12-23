"""Work that must reach its end once it has begun, although nobody waits for it any more."""

import asyncio
from collections.abc import Coroutine


async def to_its_end[T](work: Coroutine[object, object, T]) -> T:
    """Run `work` and return its result. A cancelled caller is cancelled once `work` is done.

    For work that commits something and then acts on it: a caller that goes away in between would
    leave the commit without its action."""
    task = asyncio.ensure_future(work)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            _ = await asyncio.wait({task})
        except asyncio.CancelledError as error:
            cancelled = error
    if cancelled is not None:
        raise cancelled from (None if task.cancelled() else task.exception())
    return task.result()
