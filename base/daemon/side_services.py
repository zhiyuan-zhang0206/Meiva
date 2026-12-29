"""What runs beside the core of a Host and may be down while the core serves.

The core is what every message and turn needs: configuration, `host.db`, delivery, turns and the
control port. Whatever else a Host starts goes through `SideServices`: it starts on its own, and
when it fails the Host goes on, says so in `/healthz`, and starts it again.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Final

from base.api_contracts.host.transport.supervisor.health import SideServiceHealth, SideServiceState
from base.db.sqlite.schema import SchemaVersionError

_log = logging.getLogger(__name__)
# An attempt costs little, and what a service waits for (an interface, a freed port) comes back within
# seconds to minutes: this bounds how long it stays down after that.
LONGEST_RETRY_S: Final = 15.0
# How old the state of a service that is only opened can be, and how long the Host waits for its first
# check before it goes on without the answer.
CHECK_S: Final = 5.0
_FIRST_CHECK_S: Final = 2.0


@dataclass(slots=True)
class SideService:
    """One side service, as its own code reports on it."""

    name: str
    clock: Callable[[], float]
    _state: SideServiceState = field(default="starting", init=False)
    _reason: str | None = field(default=None, init=False)
    _up_since: float | None = field(default=None, init=False)

    def up(self) -> None:
        if self._state == "degraded":
            _log.info("Side service %s works again", self.name)
        if self._state != "up":
            self._up_since = self.clock()
        self._state, self._reason = "up", None

    def degraded(self, error: BaseException) -> None:
        """It does not work, and the Host goes on without it."""
        reason = f"{type(error).__name__}: {error}"
        if reason != self._reason:
            _log.warning("Side service %s is degraded: %s", self.name, reason, exc_info=error)
        self._state, self._reason, self._up_since = "degraded", reason, None

    @property
    def up_for(self) -> float:
        return 0.0 if self._up_since is None else self.clock() - self._up_since

    def health(self) -> SideServiceHealth:
        return SideServiceHealth(name=self.name, state=self._state, reason=self._reason)


type Serve = Callable[[SideService], Awaitable[None]]


def always(run: Callable[[], Awaitable[None]]) -> Serve:
    """A loop that has nothing to open: it is up as soon as it runs."""

    async def serve(service: SideService) -> None:
        service.up()
        await run()

    return serve


@dataclass(slots=True)
class SideServices:
    """The side services of one Host. Their tasks never fail, so they cannot end the Host."""

    tasks: asyncio.TaskGroup
    stop: asyncio.Event
    first_retry_s: float
    longest_retry_s: float = LONGEST_RETRY_S
    check_s: float = CHECK_S
    _services: list[SideService] = field(default_factory=list[SideService], init=False)

    def start(
        self, name: str, serve: Serve, *, close: Callable[[], None] | None = None
    ) -> asyncio.Task[None]:
        """Run `serve` until the Host stops, or until it returns, which means that it is done.

        `serve` calls `up` once it works; an error it raises is why it does not, and it is run
        again after a wait that doubles up to `longest_retry_s`. `close` ends, on a worker thread
        and only when the Host stops, what has to outlive a failure of `serve`."""
        service = SideService(name, asyncio.get_running_loop().time)
        self._services.append(service)
        return self.tasks.create_task(
            self._keep(service, serve, close), name=f"side-service:{name}"
        )

    async def keep_open(self, name: str, check: Callable[[], None]) -> None:
        """Start a service that others use and that has no loop of its own.

        `check` opens it, or finds that it still works, and raises when it does not. It runs on a
        worker thread every `check_s`, so a service that breaks later is seen too. Its first run is
        over when this returns, unless it takes long: whoever reads `/healthz` finds what the
        service opens."""
        checked = asyncio.Event()

        async def serve(service: SideService) -> None:
            while not self.stop.is_set():
                try:
                    await asyncio.to_thread(check)
                    service.up()
                finally:
                    checked.set()
                with suppress(TimeoutError):
                    _ = await asyncio.wait_for(self.stop.wait(), timeout=self.check_s)

        _ = self.start(name, serve)
        with suppress(TimeoutError):
            _ = await asyncio.wait_for(checked.wait(), timeout=_FIRST_CHECK_S)

    def health(self) -> tuple[SideServiceHealth, ...]:
        return tuple(service.health() for service in self._services)

    async def _keep(
        self, service: SideService, serve: Serve, close: Callable[[], None] | None
    ) -> None:
        try:
            await self._retry(service, serve)
        finally:
            if close is not None:
                await asyncio.shield(asyncio.to_thread(close))

    async def _retry(self, service: SideService, serve: Serve) -> None:
        wait = self.first_retry_s
        while not self.stop.is_set():
            try:
                await serve(service)
            # A database of another release raises `SchemaVersionError`, which no `except Exception`
            # catches; here it is one more reason why a side service does not work.
            except (Exception, SchemaVersionError) as error:
                if service.up_for > self.longest_retry_s:
                    wait = self.first_retry_s
                service.degraded(error)
            else:
                service.up()
                return
            with suppress(TimeoutError):
                _ = await asyncio.wait_for(self.stop.wait(), timeout=wait)
            wait = min(self.longest_retry_s, wait * 2)
