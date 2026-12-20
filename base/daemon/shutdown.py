# meiva:note
# Route service stop signals through cleanup, then leave without thread joins.
#
# Normal stop requests SIGTERM. Loop-managed sidecars schedule cancellation after
# the current callback. Older entry points still use KeyboardInterrupt unwind.
# Normal stop waits for actual completion and reports an incomplete stop on
# timeout; only an explicit force request interrupts the remaining resources.
#
# Launchers exec into the daemon before direct SIGTERM delivery. SIGINT keeps
# Python's existing handler.
#
# Where present, the repeated-SIGTERM guard stays at each daemon's call site.
# The daemons with an explicit drain cancel and await remaining loop tasks so
# ``run()``'s cleanup can finish, then call ``base.host.exit_codes.hard_exit``, which
# leaves without joining threads (see its docstring for why the runner is not closed).
#
# The in-flight work varies: agent-host recorders, delivery recovery, adapter
# calls, heartbeat grading, page reconciliation, memory search loading, indexer
# embedding, event maintenance, and watchdog checks all use threads. Labeler can
# use the default executor for DNS even though it declares no long executor job;
# backup's child-process dump has no long executor job. Their ``run()`` cleanup
# handles owned resources before exit; unfinished reconciliation is re-derived on
# restart and indexer failures stay dirty on disk.

from __future__ import annotations

import asyncio
import contextlib
import signal
import types
from collections.abc import AsyncGenerator, Callable, Coroutine, Generator

from base.log import logger


def cancel_and_drain(
    runner: asyncio.Runner, *, interrupted_by: KeyboardInterrupt | None = None
) -> list[Exception]:
    """Cancel loop tasks and return their ordinary failures after cleanup.

    ``return_exceptions=True`` lets every task's ``finally`` run. Keep the
    exception objects and their gather order for each daemon's existing log;
    ``CancelledError`` is a BaseException and is deliberately not a failure.
    A TaskGroup may replay the exact stop already caught by the caller. When
    that object is supplied as ``interrupted_by``, resume the same gather until
    cleanup completes, without cancelling its tasks again. Another interrupt,
    or an unknown error obtaining or driving the loop, still propagates.
    Without an explicit interruption identity, no replay is consumed.
    The default executor is deliberately not drained.
    """
    loop = runner.get_loop()
    tasks = asyncio.all_tasks(loop)
    for task in tasks:
        task.cancel()
    pending = asyncio.gather(*tasks, return_exceptions=True)
    while True:
        try:
            results = loop.run_until_complete(pending)
        except KeyboardInterrupt as repeated:
            if repeated is not interrupted_by:
                raise
        else:
            break
    return [result for result in results if isinstance(result, Exception)]


def install_graceful_shutdown(label: str) -> None:
    """Route SIGTERM into the daemon's cleanup path.

    Call once from a daemon's `main()`, before its loop starts. `label` names
    the daemon in the shutdown log line (e.g. ``"labeler"``).

    SIGINT is left on Python's default handler, which already raises
    ``KeyboardInterrupt``.
    """

    def _handler(signum: int, _frame: types.FrameType | None) -> None:
        logger.info(
            "[{service}] received {sig}, shutting down",
            service=label,
            sig=signal.Signals(signum).name,
        )
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _handler)


@contextlib.contextmanager
def sigterm_requests_exit(label: str, request: Callable[[], None]) -> Generator[None]:
    loop = asyncio.get_running_loop()
    previous = signal.getsignal(signal.SIGTERM)
    received = False

    def _on_sigterm() -> None:
        nonlocal received
        received = True
        logger.info("[{service}] received SIGTERM, exiting gracefully", service=label)
        request()

    loop.add_signal_handler(signal.SIGTERM, _on_sigterm)
    try:
        yield
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        signal.signal(signal.SIGTERM, signal.SIG_IGN if received else previous)


_SIDECAR_STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)


@contextlib.contextmanager
def shutdown_signals(
    request: Callable[[], None], *, loop: asyncio.AbstractEventLoop | None = None
) -> Generator[None]:
    """Route daemon stop signals to a request for the lifetime of its cleanup scope."""

    def handle(_signum: int, _frame: types.FrameType | None) -> None:
        request()

    with contextlib.ExitStack() as restore:
        for sig in _SIDECAR_STOP_SIGNALS:
            previous = signal.getsignal(sig)
            if loop is None:
                _ = signal.signal(sig, handle)
                _ = restore.callback(signal.signal, sig, previous)
            else:
                try:
                    loop.add_signal_handler(sig, request)
                except NotImplementedError:
                    continue
                _ = restore.callback(signal.signal, sig, previous)
                _ = restore.callback(loop.remove_signal_handler, sig)
        yield


@contextlib.asynccontextmanager
async def shutdown_event() -> AsyncGenerator[asyncio.Event, None]:
    """Yield the event SIGTERM and SIGINT set while an async daemon is serving or draining."""
    stop = asyncio.Event()
    with shutdown_signals(stop.set, loop=asyncio.get_running_loop()):
        yield stop


def run_until_shutdown(
    label: str,
    body: Coroutine[object, object, None],
    *,
    on_interrupt: Callable[[], None],
) -> list[Exception]:
    """Run a sidecar and drain its loop on stop, leaving the runner open for the hard exit."""
    runner = asyncio.Runner()
    try:
        stopped = runner.run(_serve_until_stop(label, body, on_interrupt))
    except KeyboardInterrupt as interrupt:
        for stop_signal in _SIDECAR_STOP_SIGNALS:
            _ = signal.signal(stop_signal, signal.SIG_IGN)
        return [
            RuntimeError("shutdown interrupted outside loop-managed cleanup"),
            *cancel_and_drain(runner, interrupted_by=interrupt),
        ]
    return cancel_and_drain(runner) if stopped else []


async def _serve_until_stop(
    label: str,
    body: Coroutine[object, object, None],
    on_interrupt: Callable[[], None],
) -> bool:
    loop = asyncio.get_running_loop()
    serving = asyncio.current_task()
    if serving is None:
        raise RuntimeError("the daemon must run in an asyncio task")
    requested = False

    def request(stop_signal: signal.Signals) -> None:
        nonlocal requested
        if requested:
            logger.info(
                "[{service}] received {sig} during shutdown, continuing cleanup",
                service=label,
                sig=stop_signal.name,
            )
            return
        requested = True
        logger.info(
            "[{service}] received {sig}, exiting gracefully", service=label, sig=stop_signal.name
        )
        on_interrupt()
        if not serving.cancelling():
            _ = serving.cancel()

    previous = {stop_signal: signal.getsignal(stop_signal) for stop_signal in _SIDECAR_STOP_SIGNALS}
    for stop_signal in _SIDECAR_STOP_SIGNALS:
        loop.add_signal_handler(stop_signal, request, stop_signal)
    try:
        await body
    except asyncio.CancelledError:
        if not requested or serving.uncancel() > 0:
            raise
    finally:
        if not requested:
            for stop_signal, handler in previous.items():
                _ = loop.remove_signal_handler(stop_signal)
                _ = signal.signal(stop_signal, handler)
    return requested
