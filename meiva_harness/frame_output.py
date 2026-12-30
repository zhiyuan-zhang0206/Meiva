"""Ordered stdio output. Only draft deltas may be dropped under backpressure."""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from typing import BinaryIO

from base.api_contracts.harness.arp.events import ArpEvent, ReasoningDelta, TextDelta
from base.api_contracts.harness.arp.jsonl import dump_event
from base.log import logger

# Bound queued frame references during a stalled drain. Keep a separate reserve so the stdin
# dispatcher can report admission/rejection without ever waiting on stdout. Saturating that reserve
# violates the connection's flow control: refuse the next command before admitting it.
_PREVIEW_LIMIT = 8
_GRAPH_LIMIT = 32
_RECEIPT_LIMIT = 64


class FrameOutput:
    def __init__(self, write_event: Callable[[ArpEvent], Awaitable[None]]) -> None:
        self._write_event = write_event
        self._ready = asyncio.Event()
        self._space = asyncio.Event()
        self._frames: deque[ArpEvent] = deque()
        self._done = False
        self._aborted = False
        self._dropped = 0
        self._loop = asyncio.get_running_loop()

    def _append(self, event: ArpEvent) -> None:
        self._frames.append(event)
        self._ready.set()

    def preview(self, event: TextDelta | ReasoningDelta) -> None:
        if len(self._frames) < _PREVIEW_LIMIT:
            self._append(event)
        else:
            self._dropped += 1

    def receipt(self, event: ArpEvent) -> None:
        if len(self._frames) >= _RECEIPT_LIMIT:
            raise ValueError("Meiva Harness input receipt backlog exhausted")
        self._append(event)

    async def send(self, event: ArpEvent) -> None:
        while len(self._frames) >= _GRAPH_LIMIT and not self._aborted:
            self._space.clear()
            _ = await self._space.wait()
        if self._aborted:
            raise BrokenPipeError("Meiva Harness stdout is closed")
        self._append(event)

    def send_from_worker(self, event: ArpEvent) -> None:
        """The synchronous usage recorder runs on a worker and may wait for its frame."""
        asyncio.run_coroutine_threadsafe(self.send(event), self._loop).result()

    def finish(self) -> None:
        self._done = True
        self._ready.set()

    async def run(self) -> None:
        try:
            while self._frames or not self._done:
                if not self._frames:
                    self._ready.clear()
                    _ = await self._ready.wait()
                    continue
                event = self._frames.popleft()
                self._space.set()
                await self._write_event(event)
        finally:
            self._aborted = True
            self._space.set()
            if self._dropped:
                logger.debug(
                    "Dropped {} Meiva Harness preview deltas under backpressure", self._dropped
                )


async def write_stream(output: BinaryIO, event: ArpEvent) -> None:
    """Flush one frame on the writer's worker, with the OS pipe allowed to block there."""

    def write() -> None:
        _ = output.write(dump_event(event))
        output.flush()

    await asyncio.to_thread(write)
