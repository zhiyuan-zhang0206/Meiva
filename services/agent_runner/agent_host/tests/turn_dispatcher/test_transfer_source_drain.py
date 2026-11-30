import asyncio
import json
from pathlib import Path

from base.clock import SYSTEM_TIMERS
from services.agent_runner.agent_host.dispatcher import TurnScheduler
from services.agent_runner.agent_host.health_routes import drain_transfer_source_route
from services.agent_runner.agent_host.stall_guard import HostRestartRequiredError

_TRANSFER_ID = "aa" * 16


async def test_drain_waits_for_retirement_and_leaves_other_agent_running(tmp_path: Path) -> None:
    target_entered = asyncio.Event()
    other_entered = asyncio.Event()
    retiring = asyncio.Event()
    retired = asyncio.Event()

    async def run(agent_id: int) -> None:
        (target_entered if agent_id == 4 else other_entered).set()
        await asyncio.Event().wait()

    async def retire(agent_id: int) -> None:
        assert agent_id == 4
        retiring.set()
        await retired.wait()

    scheduler = TurnScheduler(run, timers=SYSTEM_TIMERS)
    route = drain_transfer_source_route(scheduler, retire_runtime=retire, home=tmp_path, pid=12)
    try:
        _ = scheduler.wake(4)
        other_turn = scheduler.wake(9)
        _ = await asyncio.wait_for(target_entered.wait(), 2)
        _ = await asyncio.wait_for(other_entered.wait(), 2)

        invalid = json.dumps(
            {"agent_id": 4, "home": str(tmp_path / "other"), "pid": 12, "transfer_id": _TRANSFER_ID}
        ).encode()
        assert (await route(invalid))[0] == 409
        assert scheduler.active_agents == frozenset({4, 9})

        valid = json.dumps(
            {"agent_id": 4, "home": str(tmp_path), "pid": 12, "transfer_id": _TRANSFER_ID}
        ).encode()
        drain = asyncio.ensure_future(route(valid))
        try:
            _ = await asyncio.wait_for(retiring.wait(), 2)
            assert scheduler.active_agents == frozenset({9})
            assert scheduler.wake(4) is None
            assert scheduler.task_for(9) is other_turn
            assert not drain.done()
        finally:
            retired.set()
            status, body, _ = await drain
        assert status == 200
        assert json.loads(body) == {
            "drained": True,
            "home": str(tmp_path),
            "pid": 12,
            "transfer_id": _TRANSFER_ID,
        }
        target_entered.clear()
        new_turn = scheduler.wake(4)
        _ = await asyncio.wait_for(target_entered.wait(), 2)
        assert await route(valid) == (200, body, "application/json")
        assert scheduler.task_for(4) is new_turn
        assert new_turn is not None and not new_turn.done()
    finally:
        await scheduler.aclose()


async def test_drain_refuses_a_scheduler_slot_with_unjoined_child() -> None:
    entered = asyncio.Event()

    async def run(_agent_id: int) -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError as exc:
            raise HostRestartRequiredError("turn's child is still live") from exc

    async def retire(_agent_id: int) -> None:
        raise AssertionError("Cannot retire a runtime while a previous writer is unjoined")

    scheduler = TurnScheduler(run, timers=SYSTEM_TIMERS)
    try:
        _ = scheduler.wake(4)
        _ = await asyncio.wait_for(entered.wait(), 2)
        assert not await scheduler.drain_transfer_source(4, retire_runtime=retire)
        assert not scheduler.active_agents
        assert scheduler.restart_required
        assert not await scheduler.drain_transfer_source(4, retire_runtime=retire)
    finally:
        await scheduler.aclose()


async def test_host_refuses_drain_when_harness_retirement_cannot_join(tmp_path: Path) -> None:
    async def run(_agent_id: int) -> None:
        raise AssertionError("No turn was woken")

    async def retire(_agent_id: int) -> None:
        raise TimeoutError("Join timed out")

    scheduler = TurnScheduler(run, timers=SYSTEM_TIMERS)
    try:
        route = drain_transfer_source_route(scheduler, retire_runtime=retire, home=tmp_path, pid=12)
        body = json.dumps(
            {"agent_id": 4, "home": str(tmp_path), "pid": 12, "transfer_id": _TRANSFER_ID}
        ).encode()
        assert (await route(body))[0] == 409
    finally:
        await scheduler.aclose()
