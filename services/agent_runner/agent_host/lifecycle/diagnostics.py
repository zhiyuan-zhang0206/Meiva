import asyncio
import inspect
import logging
import signal
import sys
from collections.abc import AsyncGenerator, Coroutine, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import PurePath
from types import AsyncGeneratorType, CoroutineType, FrameType


async def run_with_stack_diagnostics(
    body: Coroutine[object, object, None], logger: logging.Logger
) -> None:
    async with stack_diagnostics(logger):
        await body


@asynccontextmanager
async def stack_diagnostics(logger: logging.Logger) -> AsyncGenerator[None]:
    loop = asyncio.get_running_loop()
    previous = signal.getsignal(signal.SIGUSR2)
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agent-host-stack")
    pending: list[asyncio.Task[None]] = []

    async def capture() -> None:
        threads = sys._current_frames()
        tasks = sorted(
            (item.get_name(), _await_stack(item.get_coro())) for item in asyncio.all_tasks(loop)
        )
        await loop.run_in_executor(executor, _write_dump, logger, threads, tasks)

    async with asyncio.TaskGroup() as group:

        def request() -> None:
            if not pending or pending[0].done():
                pending[:] = [group.create_task(capture(), name="agent-host-stack-dump")]

        loop.add_signal_handler(signal.SIGUSR2, request)
        try:
            yield
        finally:
            _ = loop.remove_signal_handler(signal.SIGUSR2)
            _ = signal.signal(signal.SIGUSR2, previous)
            for task in pending:
                _ = task.cancel()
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
    logger: logging.Logger, threads: dict[int, FrameType], tasks: list[tuple[str, tuple[str, ...]]]
) -> None:
    lines = [f"SIGUSR2 stack dump ({len(threads)} threads, {len(tasks)} asyncio tasks)"]
    for ident, frame in sorted(threads.items()):
        lines.append(f"Thread {ident}")
        lines.extend(f"  {entry}" for entry in reversed(tuple(_thread_stack(frame))))
    for name, stack in tasks:
        lines.append(f"Task {name!r}")
        lines.extend(f"  {entry}" for entry in stack)
    logger.warning("%s", "\n".join(lines))
