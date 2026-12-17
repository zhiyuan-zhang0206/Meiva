"""A stop request reaches a running turn on its own loop, in band when the harness takes it."""

import asyncio

from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnRecord,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.settlement.execution import TurnExecution

_RUNNING = HostTurnRecord(7, "a" * 64, "b" * 64, 0, HostTurnStatus.RUNNING)


async def _execution(
    interrupt: list[bool] | None,
) -> tuple[TurnExecution[HostTurnRecord], asyncio.Event]:
    release = asyncio.Event()

    async def turn() -> HostTurnRecord:
        _ = await release.wait()
        return _RUNNING

    def take() -> bool:
        assert interrupt is not None
        interrupt.append(True)
        return True

    task = asyncio.create_task(turn())
    hook = None if interrupt is None else take
    return TurnExecution(7, 0, task, cooperative_cancel=False, interrupt=hook), release


async def test_a_stop_from_a_worker_thread_is_taken_in_band_on_the_loop() -> None:
    asked: list[bool] = []
    execution, release = await _execution(asked)
    await asyncio.to_thread(execution.signal_cancel, _RUNNING)
    while not asked:
        await asyncio.sleep(0)
    assert execution.cancelling and not execution.task.cancelling()
    await asyncio.to_thread(execution.signal_cancel, _RUNNING)
    await asyncio.sleep(0)
    assert asked == [True], "one request reaches the harness once"
    release.set()
    assert await execution.task == _RUNNING


async def test_a_stop_no_harness_takes_cancels_the_turn() -> None:
    execution, _ = await _execution(None)
    execution.signal_cancel(_RUNNING)
    assert execution.cancelling
    await asyncio.sleep(0)
    assert execution.task.cancelled()
