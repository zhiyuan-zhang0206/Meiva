"""A `PtyService` inside the test process, for the orderings a real service meets only by chance.

A shell it forks here dies at once: pytest's exec guard refuses the child's exec. Tests that
need a working shell start the real service (`pty_service.py`).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import time
from collections.abc import AsyncGenerator, Callable, Coroutine
from pathlib import Path

from base.clock import SYSTEM_TIMERS, Timers
from base.host.env.processes import ProcessHomes
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL, ProcessControl
from meiva_meta_harness.pty_sessions.service import PtyService


def make_service(
    home: Path,
    *,
    now: Callable[[], float] = time.time,
    timers: Timers = SYSTEM_TIMERS,
    process_control: ProcessControl = SYSTEM_PROCESS_CONTROL,
) -> PtyService:
    return PtyService(
        home=home,
        base_environ={"PATH": "/usr/bin:/bin"},
        homes=ProcessHomes(home, home, home),
        process_control=process_control,
        timers=timers,
        now=now,
        pid=os.getpid(),
    )


def run_scenario[T](scenario: Coroutine[object, object, T]) -> T:
    """`asyncio.run` that puts back the signal handlers the service's loop replaces."""
    replaced = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
    try:
        return asyncio.run(scenario)
    finally:
        for signum, handler in replaced.items():
            _ = signal.signal(signum, handler)


@contextlib.asynccontextmanager
async def serving(service: PtyService, path: Path) -> AsyncGenerator[None]:
    """`service` on this test's loop from its socket's appearance; stopped as SIGTERM stops it."""
    serve = asyncio.create_task(service.serve(path))
    try:
        async with asyncio.timeout(10):
            while not path.exists():
                await asyncio.sleep(0.005)
        yield
    finally:
        service._request_stop(signal.SIGTERM)
        async with asyncio.timeout(20):
            await serve
