# meiva:note
# Nonblocking output owned by the invocation that launched its known process.
#
# Loop readiness, polling and the final drain after the group kill pump the same descriptor. There is no reader
# thread or executor worker to outlive cancellation of the invocation.

import asyncio
import codecs
import os
import select
from typing import IO, Protocol

from base.clock import Timers


class _PipedProcess(Protocol):
    @property
    def stdout(self) -> IO[bytes] | None: ...


class OutputSink(Protocol):
    def write(self, s: str, /) -> int: ...


class ExecOutputPipe:
    """One merged output pipe; EOF, rather than a timed wait, settles it."""

    def __init__(self, proc: _PipedProcess, stream: OutputSink, timers: Timers) -> None:
        if proc.stdout is None:
            raise RuntimeError("exec child has no output pipe")
        self.stdout = proc.stdout
        self.descriptor = self.stdout.fileno()
        self.stream = stream
        self.timers = timers
        self.closed = False
        self.error: BaseException | None = None
        # A read ends at a byte count, not at a character: the bytes of a split one wait here.
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.loop: asyncio.AbstractEventLoop | None = None
        os.set_blocking(self.descriptor, False)

    def watch(self) -> None:
        """The invocation's loop owns readiness; its poll still owns publication."""
        self.loop = asyncio.get_running_loop()
        self.loop.add_reader(self.descriptor, self.read_ready)

    def read_ready(self) -> None:
        """Retain a callback failure for the invocation's poll or tail owner."""
        try:
            self.pump()
        except BaseException as error:
            self.error = error
            self.close()

    def pump(self) -> None:
        """Read at most 256 KiB per beat so output cannot starve cancellation."""
        if self.error is not None:
            raise self.error
        if self.closed:
            return
        try:
            for _ in range(4):
                chunk = os.read(self.descriptor, 65536)
                text = self.decoder.decode(chunk, final=not chunk)
                if text:
                    self.stream.write(text)
                if not chunk:
                    self.close()
                    return
        except BlockingIOError:
            return
        except (OSError, ValueError):
            # Match the existing broken-pipe best-effort capture contract.
            self.close()

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            if self.loop is not None:
                self.loop.remove_reader(self.descriptor)
            self.stdout.close()

    async def finish(self, timeout: float) -> None:
        """Pump the bounded tail; a retained writer remains explicitly unresolved."""
        deadline = self.timers.monotonic() + timeout
        self.pump()
        while not self.closed:
            self.pump()
            if self.closed or self.timers.monotonic() >= deadline:
                return
            await self.timers.asleep(min(0.01, max(0, deadline - self.timers.monotonic())))

    # meiva:note
    # The only wait here is `select.select`, which blocks in real time: a manual `Timers` moves the
    # deadline but not the wait, so this tail is not one a test drives with a manual clock.
    def finish_now(self, timeout: float) -> None:
        """Bounded synchronous tail for Runner-wide cancellation of async owners."""
        deadline = self.timers.monotonic() + timeout
        self.pump()
        while not self.closed:
            self.pump()
            if self.closed or self.timers.monotonic() >= deadline:
                return
            select.select([self.stdout], [], [], max(0, deadline - self.timers.monotonic()))
