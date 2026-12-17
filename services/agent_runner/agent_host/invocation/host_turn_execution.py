import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnRecord,
    HostTurnStatus,
)


# meiva:note
# The executor's handle on one running turn. A cancel request can arrive on a worker thread (the
# transaction of an HTTP or MCP handler), so it moves to the loop that runs the turn. There the
# harness may take the request in band: it asks the provider to end the turn and keeps the process,
# so a Claude CLI keeps its background work, and the turn settles from what the provider reports.
# Only when the harness does not take it is the turn's task cancelled.
# meiva:link base/lm/harness/docs/owner-turn.md
@dataclass(slots=True)
class TurnExecution[T]:
    inbox_id: int
    generation: int
    task: asyncio.Task[T]
    cooperative_cancel: bool
    interrupt: Callable[[], bool] | None = None
    loop: asyncio.AbstractEventLoop = field(default_factory=asyncio.get_running_loop)
    cancelling: bool = False
    shutdown_cancelling: bool = False

    def signal_cancel(self, record: HostTurnRecord) -> None:
        if record.status is not HostTurnStatus.RUNNING or (record.inbox_id, record.generation) != (
            self.inbox_id,
            self.generation,
        ):
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            self._cancel()
        else:
            _ = self.loop.call_soon_threadsafe(self._cancel)

    def _cancel(self) -> None:
        if self.cooperative_cancel or self.cancelling or self.task.done():
            return
        self.cancelling = True
        if self.interrupt is None or not self.interrupt():
            _ = self.task.cancel()
