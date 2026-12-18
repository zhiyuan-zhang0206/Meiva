# meiva:note
# The harness end of one E8 connection: submit a `run`, stream its `output`, forward a cancel,
# return its `exited`. Several runs may share the connection; replies are routed by unit id.
#
# When the connection ends before a run's `exited`, that run ends as `killed_by = exec_lost`:
# whether its code finished is unknown, and its process group died with the Execution Host's pipe
# (`_HostDeathWatch`). The connection ends once the supervisor, having reaped a dead Execution
# Host, closes the end it kept (`AgentExecLink.peer`), so every frame written before the death is
# still read first.
# meiva:link meiva_exec/README.md

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
from collections.abc import Callable
from typing import Protocol

from .protocol import Cancel, Exited, FrameError, KilledBy, Output, Run, RunReply
from .wire import FramedSocket

_log = logging.getLogger(__name__)


class ExecRunner(Protocol):
    async def run(
        self, spec: Run, *, on_output: Callable[[str], object], cancel: asyncio.Event
    ) -> Exited: ...


# meiva:note
# How long a cancelled submitter waits for the unit's `exited`: the cancel grace plus the reap.
_CANCEL_SETTLE_S = 10.0


async def _until_exited(
    queue: asyncio.Queue[RunReply | None], reply: asyncio.Task[RunReply | None] | None
) -> None:
    frame = await reply if reply is not None else await queue.get()
    while isinstance(frame, Output):
        frame = await queue.get()


def lost(unit_id: str) -> Exited:
    return Exited(unit_id, None, KilledBy.EXEC_LOST)


class HarnessLink:
    def __init__(self, sock: socket.socket) -> None:
        self.link = FramedSocket(sock)
        self.pending: dict[str, asyncio.Queue[RunReply | None]] = {}
        self.reader: asyncio.Task[None] | None = None
        self.lost = False

    def _start_reader(self) -> None:
        if self.reader is None:
            self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            while True:
                received = await self.link.receive()
                if received is None:
                    return
                frame = received.frame
                if not isinstance(frame, (Output, Exited)):
                    _log.error("the Execution Host sent %s on a run link", type(frame).__name__)
                    return
                queue = self.pending.get(frame.unit_id)
                if queue is not None:
                    queue.put_nowait(frame)
        except (FrameError, OSError) as error:
            _log.error("the run link to the Execution Host failed: %s", error)
        finally:
            self.lost = True
            for queue in self.pending.values():
                queue.put_nowait(None)
            self.link.close()

    async def run(
        self, spec: Run, *, on_output: Callable[[str], object], cancel: asyncio.Event
    ) -> Exited:
        if self.lost:
            return lost(spec.unit_id)
        self._start_reader()
        queue: asyncio.Queue[RunReply | None] = asyncio.Queue()
        self.pending[spec.unit_id] = queue
        cancelled = asyncio.ensure_future(cancel.wait())
        reply: asyncio.Task[RunReply | None] | None = None
        try:
            try:
                await self.link.send(spec)
            except OSError:
                return lost(spec.unit_id)
            cancel_sent = False
            while True:
                if reply is None:
                    reply = asyncio.ensure_future(queue.get())
                if cancel_sent:
                    _ = await asyncio.wait((reply,))
                else:
                    _ = await asyncio.wait((reply, cancelled), return_when=asyncio.FIRST_COMPLETED)
                if cancelled.done() and not cancel_sent:
                    cancel_sent = True
                    with contextlib.suppress(OSError):
                        await self.link.send(Cancel(spec.unit_id))
                if not reply.done():
                    continue
                frame, reply = reply.result(), None
                if frame is None:
                    return lost(spec.unit_id)
                if isinstance(frame, Output):
                    _ = on_output(frame.text)
                    continue
                return frame
        except asyncio.CancelledError:
            # meiva:note
            # The submitter's own deadline (its outer shield) gave up on the run, but the
            # Execution Host still owns the process: ask it to stop the unit and wait, bounded,
            # for its `exited`, so the unit is reaped before the submitter removes its files.
            with contextlib.suppress(OSError):
                await self.link.send(Cancel(spec.unit_id))
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(_until_exited(queue, reply), _CANCEL_SETTLE_S)
            raise
        finally:
            _ = self.pending.pop(spec.unit_id, None)
            for waiter in (cancelled, reply):
                if waiter is not None and not waiter.done():
                    _ = waiter.cancel()

    def close(self) -> None:
        self.lost = True
        if self.reader is not None:
            _ = self.reader.cancel()
        self.link.close()
