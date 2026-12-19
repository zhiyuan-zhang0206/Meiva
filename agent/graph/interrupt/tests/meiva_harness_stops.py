# meiva:note
# Stand-ins for the host's durable stop authority, the one thing the interrupt watcher polls.
# `ScriptedStops` hands over the stops a test queues, the way the host's `poll_stop` returns a
# claimed stop request for the admitted turn; binding it to a turn's resources is what makes the
# watcher start. `ParkedStops` parks the poll until the watcher is cancelled and then does what
# its constructor said, so the faults an exit has to survive (a watcher that raises while
# unwinding, stays wedged past the bound, or swallows the cancel) are produced where the watcher
# meets its resource instead of in a coroutine handed to the owner.
# meiva:link agent/graph/docs/interrupt-ownership.md

import asyncio
import itertools
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4

from base.agents.messages.inbound import InterruptReason
from base.native_process.runtime_incarnation import StopKind, StopRequest
from base.native_process.turn_identity import HostedTurnResources, MeivaHarnessTurn

__all__ = ["ParkedStops", "ScriptedStops"]

_ADMITTED_AT = datetime(2026, 1, 1, tzinfo=UTC)


class ScriptedStops:
    def __init__(self, agent_id: int, *, turn: int = 1) -> None:
        self.lease_id = uuid4()
        self.generation = uuid4()
        self._pending: deque[StopRequest] = deque()
        self._ids = itertools.count(1)
        self.meiva_harness_turn = MeivaHarnessTurn(
            agent_id, self.lease_id, turn, self.poll, generation=self.generation
        )

    # meiva:note
    # Stages a stop for the bound turn, or for `turn` when a test needs one aimed elsewhere.
    def queue(
        self, kind: StopKind, *, source: str = "user", turn: int | None = None
    ) -> StopRequest:
        request = StopRequest(
            command_id=next(self._ids),
            kind=kind,
            reason=InterruptReason.for_control(kind, source),
            source=source,
            lease_id=self.lease_id,
            generation=self.generation,
            turn=self.meiva_harness_turn.turn if turn is None else turn,
            scope="foreground",
            deadline=_ADMITTED_AT + timedelta(minutes=1),
            admission_at=_ADMITTED_AT,
        )
        self._pending.append(request)
        return request

    async def poll(self, restart: Literal["restart"] | None) -> StopRequest | None:
        return self._pending.popleft() if self._pending else None

    def bind(self, resources: HostedTurnResources) -> HostedTurnResources:
        resources.meiva_harness_turn = self.meiva_harness_turn
        return resources


# meiva:note
# `parked` is set once the watcher polls and `cancelled` once the cancel reaches it. The cancel
# then waits for `release` (set it from the start for a prompt unwind). It ends by raising
# `after_cancel`, or, with `handed_over`, by swallowing the cancel and returning that stop; with
# neither it propagates the cancel. Giving both is refused: the two endings exclude each other.
class ParkedStops(ScriptedStops):
    def __init__(
        self,
        *,
        release: asyncio.Event,
        after_cancel: BaseException | None = None,
        handed_over: StopKind | None = None,
    ) -> None:
        if after_cancel is not None and handed_over is not None:
            raise ValueError("a parked poll either raises after the cancel or swallows it")
        super().__init__(1)
        self.parked = asyncio.Event()
        self.cancelled = asyncio.Event()
        self._release = release
        self._after_cancel = after_cancel
        self._handed_over: StopKind | None = handed_over

    async def poll(self, restart: Literal["restart"] | None) -> StopRequest | None:
        self.parked.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            self.cancelled.set()
            await self._release.wait()
            if self._after_cancel is not None:
                raise self._after_cancel from None
            if self._handed_over is None:
                raise
        assert self._handed_over is not None
        self.queue(self._handed_over)
        return await super().poll(restart)
