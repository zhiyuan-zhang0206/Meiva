import asyncio
from types import AsyncGeneratorType, CoroutineType, FrameType


# meiva:link meiva_harness/agent/graph/docs/node-lifecycle.md
def awaiter_chain_lines(task: asyncio.Task[object]) -> list[str]:
    lines: list[str] = []
    awaitable: object | None = task.get_coro()
    while awaitable is not None:
        frame = _frame_of(awaitable)
        if frame is not None:
            code = frame.f_code
            lines.append(f'  File "{code.co_filename}", line {frame.f_lineno}, in {code.co_name}')
        awaitable = _awaited_by(awaitable)
    return lines


def _frame_of(awaitable: object) -> FrameType | None:
    if isinstance(awaitable, CoroutineType):
        return awaitable.cr_frame
    if isinstance(awaitable, AsyncGeneratorType):
        return awaitable.ag_frame
    return None


def _awaited_by(awaitable: object) -> object | None:
    if isinstance(awaitable, CoroutineType):
        return awaitable.cr_await
    if isinstance(awaitable, AsyncGeneratorType):
        return awaitable.ag_await
    return None
