from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence
from typing import Protocol

from base.lm.harness.cancel import CancelReport
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.events import BridgeEvent, ContextUsage
from base.lm.harness.session import BackgroundWork

# meiva:note
# The operations every harness adapter session offers the host: one session type per CLI,
# behind one surface. A CLI that cannot perform an operation the others share is adapter work
# unless its protocol truly has no equivalent; an operation whose CLI is too old raises an
# error naming the supported version.
# meiva:link base/lm/harness/docs/harness.md


class HarnessSession(Protocol):
    harness: str

    @property
    def generation(self) -> int: ...

    async def start(self, *, resume: str | None = None) -> None: ...

    async def close(self, *, reason: str = "closed") -> None: ...

    def events(self) -> AsyncGenerator[BridgeEvent, None]: ...

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None: ...

    async def steer(self, entry: HarnessInput, turn_id: str, generation: int) -> bool: ...

    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport: ...

    async def compact(self) -> None: ...

    def context_usage(self) -> ContextUsage | None: ...

    def background_work(self) -> BackgroundWork: ...
