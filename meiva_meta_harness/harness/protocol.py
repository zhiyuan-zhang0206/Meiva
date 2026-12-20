from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence
from typing import Protocol

from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import ArpEvent, ContextUsage
from meiva_meta_harness.harness.cancel import CancelReport
from meiva_meta_harness.harness.delivery import HarnessInput
from meiva_meta_harness.harness.session import BackgroundWork

# meiva:note
# The operations every harness adapter session offers the host: one session type per CLI,
# behind one surface. A CLI that cannot perform an operation the others share is adapter work
# unless its protocol truly has no equivalent; an operation whose CLI is too old raises an
# error naming the supported version.
# meiva:link meiva_meta_harness/harness/docs/harness.md


class HarnessSession(Protocol):
    harness: str

    @property
    def generation(self) -> int: ...

    async def start(self, *, resume: str | None = None) -> None: ...

    async def close(self, *, reason: str = "closed") -> None: ...

    def events(self) -> AsyncGenerator[ArpEvent, None]: ...

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None: ...

    async def steer(self, command: SteerCommand) -> bool: ...

    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport: ...

    async def compact(self) -> None: ...

    def context_usage(self) -> ContextUsage | None: ...

    def background_work(self) -> BackgroundWork: ...
