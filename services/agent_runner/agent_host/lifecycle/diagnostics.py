import asyncio
import inspect
import logging
import signal
import sys
from collections.abc import Generator, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path, PurePath
from tempfile import NamedTemporaryFile
from types import AsyncGeneratorType, CoroutineType, FrameType


@contextmanager
def stack_diagnostics(
    loop: asyncio.AbstractEventLoop, directory: Path, logger: logging.Logger
) -> Generator[None]:
    previous = signal.getsignal(signal.SIGUSR2)
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agent-host-stack")
    pending: list[Future[None]] = []
    active = True

    def capture() -> None:
        if not active or (pending and not pending[0].done()):
            return
        try:
            threads = sys._current_frames()
            tasks = sorted(
                (item.get_name(), _await_stack(item.get_coro())) for item in asyncio.all_tasks(loop)
            )
            pending[:] = [executor.submit(_write_dump, directory, logger, threads, tasks)]
        except Exception as exc:
            with suppress(RuntimeError):
                pending[:] = [executor.submit(_note_failure, logger, type(exc).__name__)]

    loop.add_signal_handler(signal.SIGUSR2, loop.call_soon, capture)
    try:
        yield
    finally:
        active = False
        _ = loop.remove_signal_handler(signal.SIGUSR2)
        _ = signal.signal(signal.SIGUSR2, previous)
        executor.shutdown(wait=False, cancel_futures=True)


def _location(frame: FrameType) -> str:
    code = frame.f_code
    return f"{PurePath(code.co_filename).name}:{frame.f_lineno} in {code.co_qualname}"


def _await_stack(awaitable: object) -> tuple[str, ...]:
    stack: list[str] = []
    while awaitable is not None:
        if isinstance(awaitable, CoroutineType):
            frame, awaitable = awaitable.cr_frame, awaitable.cr_await
        elif inspect.isgenerator(awaitable):
            frame, awaitable = awaitable.gi_frame, awaitable.gi_yieldfrom
        elif isinstance(awaitable, AsyncGeneratorType):
            frame, awaitable = awaitable.ag_frame, awaitable.ag_await
        else:
            stack.append(f"awaiting {type(awaitable).__name__}")
            break
        if frame is not None:
            stack.append(_location(frame))
    return tuple(stack)


def _thread_stack(frame: FrameType | None) -> Iterator[str]:
    while frame is not None:
        yield _location(frame)
        frame = frame.f_back


def _write_dump(
    directory: Path,
    logger: logging.Logger,
    threads: dict[int, FrameType],
    tasks: list[tuple[str, tuple[str, ...]]],
) -> None:
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=directory,
            prefix="sigusr2-",
            suffix=".txt",
            delete=False,
        ) as output:
            _ = output.write(
                f"SIGUSR2 stack dump ({len(threads)} threads, {len(tasks)} asyncio tasks)\n"
            )
            for ident, frame in sorted(threads.items()):
                _ = output.write(f"Thread {ident}\n")
                for entry in reversed(tuple(_thread_stack(frame))):
                    _ = output.write(f"  {entry}\n")
            for name, stack in tasks:
                _ = output.write(f"Task {name!r}\n")
                for entry in stack:
                    _ = output.write(f"  {entry}\n")
        _note(logger, "SIGUSR2 stack dump written to %s", output.name)
    except Exception as exc:
        _note_failure(logger, type(exc).__name__)


def _note_failure(logger: logging.Logger, reason: str) -> None:
    _note(logger, "SIGUSR2 stack dump failed (%s)", reason)


def _note(logger: logging.Logger, format_: str, value: str) -> None:
    with suppress(OSError, RuntimeError, ValueError):
        logger.warning(format_, value)
