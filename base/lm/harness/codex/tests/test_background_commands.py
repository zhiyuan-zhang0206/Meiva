from __future__ import annotations

import asyncio
from pathlib import Path

from base.api_contracts.harness.arp.events import TurnCompleted
from base.clock.tests.fakes import clock_over
from base.clock.tests.manual_timers import ManualTimers
from base.lm.harness.codex.app_server.commands import OpenCommands, started_at_seconds
from base.lm.harness.codex.tests.fake_app_server import FakeAppServer
from base.lm.harness.codex.tests.support import Harness, start
from base.lm.harness.delivery.tests.sent import send, send_nowait
from base.lm.harness.session import BackgroundKind


# meiva:note
# The item shape is the app-server schema's `commandExecution` thread item. When a
# `unified_exec` command is started with a short yield, the turn completes while the command's item
# does not, and the process lives under the app-server until it exits. What the app-server says when
# such a command ends later is not known, which is why the session also checks the process tree.
# meiva:link base/lm/harness/codex/docs/codex.md
def command_item(
    item_id: str = "call-1",
    *,
    command: str = "sleep 3917",
    source: str = "unifiedExecStartup",
    status: str = "inProgress",
) -> dict[str, object]:
    return {
        "type": "commandExecution",
        "id": item_id,
        "command": command,
        "cwd": "/w",
        "source": source,
        "status": status,
        "processId": "1001",
        "commandActions": [],
    }


async def stop(harness: Harness) -> None:
    # meiva:note
    # The scripted process the command stands for ends with the app-server, as a real one would;
    # left alive it is the residue the close path reports.
    harness.probe.reap(5001)
    await harness.stop()


def emit_item(harness: Harness, method: str, item: dict[str, object]) -> None:
    harness.server.emit(
        method,
        {"threadId": harness.server.thread_id, "turnId": harness.server.current_turn, "item": item},
    )


async def run_turn_starting(harness: Harness, item: dict[str, object] | None = None) -> None:
    turn = await send(harness, "start a server")
    await harness.turn_started(1)
    emit_item(harness, "item/started", item or command_item())
    harness.server.message("STARTED")
    harness.server.complete()
    _ = await asyncio.wait_for(turn.outcome(), 2)


async def test_a_command_still_running_when_its_turn_ends_is_background_work(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        await run_turn_starting(harness)
        harness.probe.spawn(5001, "sleep 3917")

        [item] = harness.session.background_work().items
        assert item.kind is BackgroundKind.COMMAND
        assert item.description == "sleep 3917"
    finally:
        await stop(harness)


async def test_a_completed_item_clears_the_command(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        await run_turn_starting(harness)
        harness.probe.spawn(5001, "sleep 3917")
        assert harness.session.background_work()

        emit_item(harness, "item/completed", command_item(status="completed"))
        await asyncio.sleep(0)

        assert not harness.session.background_work()
    finally:
        await stop(harness)


async def test_an_item_the_process_tree_does_not_back_is_not_kept_alive(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        await run_turn_starting(harness)

        assert not harness.session.background_work(), "no process beyond the app-server's own"
    finally:
        await stop(harness)


async def test_missing_app_server_pid_keeps_an_open_command_unverified(tmp_path: Path) -> None:
    harness = await start(tmp_path, server=FakeAppServer(pid=None))
    try:
        await run_turn_starting(harness)

        work = harness.session.background_work()
        assert work and work.unverified
        assert work.items == ()
        await harness.session.close()
        assert not harness.session.background_work()
    finally:
        await stop(harness)


async def test_unobservable_process_tree_does_not_erase_native_child_activity(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, observe_pid=False, server=FakeAppServer())
    try:
        await run_turn_starting(harness)
        harness.server.emit(
            "item/started",
            {
                "threadId": harness.server.thread_id,
                "turnId": harness.server.current_turn,
                "item": {"type": "subAgentActivity", "kind": "started", "agentThreadId": "child"},
            },
        )
        work = harness.session.background_work()
        assert work.unverified
        assert [(item.item_id, item.working) for item in work.items] == [("child", True)]

        emit_item(harness, "item/completed", command_item(status="completed"))
        work = harness.session.background_work()
        assert work and not work.unverified
        assert [item.item_id for item in work.items] == ["child"]
    finally:
        await stop(harness)


async def test_an_ended_turns_command_can_finish_during_a_new_turn_launch(tmp_path: Path) -> None:
    harness = await start(tmp_path, observe_pid=False)
    try:
        await run_turn_starting(harness)
        assert harness.session.background_work().unverified
        gate: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        harness.server.turn_start_gate = gate
        second = send_nowait(harness, "start something else")
        await harness.wait_until(lambda: len(harness.server.params_for("turn/start")) == 2)
        emit_item(harness, "item/completed", command_item(status="completed"))
        assert not harness.session.background_work()
        gate.set_result(None)
        await second.started()
    finally:
        await stop(harness)


async def test_a_user_shell_command_or_a_poll_is_not_new_background_work(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        await run_turn_starting(harness, command_item(source="userShell"))
        harness.probe.spawn(5001, "sleep 3917")
        assert not harness.session.background_work()

        emit_item(harness, "item/started", command_item("call-2", source="unifiedExecInteraction"))
        await asyncio.sleep(0)
        assert not harness.session.background_work()
    finally:
        await stop(harness)


async def test_a_turn_that_ended_interrupted_took_its_commands_with_it(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        turn = await send(harness, "start a server")
        await harness.turn_started(1)
        emit_item(harness, "item/started", command_item())
        harness.probe.spawn(5001, "sleep 3917")
        assert harness.session.background_work()

        harness.server.complete(status="interrupted")
        _ = await asyncio.wait_for(turn.outcome(), 2)

        assert not harness.session.background_work()
    finally:
        await stop(harness)


async def test_a_turn_the_server_starts_itself_is_observed(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        harness.server.emit(
            "turn/started",
            {
                "threadId": harness.server.thread_id,
                "turn": {"id": "server-turn", "status": "inProgress"},
            },
        )
        await asyncio.sleep(0)
        assert harness.session.background_work(), "a turn the server is running is not idle"

        harness.server.message("TIMER-1", turn_id="server-turn")
        harness.server.complete(turn_id="server-turn")
        completed = await harness.wait_for_event(TurnCompleted)
        assert completed.text == "TIMER-1"
        assert not harness.session.background_work()
    finally:
        await stop(harness)


def test_open_commands_preserves_real_started_at() -> None:
    assert started_at_seconds({"startedAtMs": True}) is None
    assert started_at_seconds({"startedAtMs": -1}, {"startedAtMs": 2500}) == 2.5
    assert started_at_seconds({"startedAtMs": 1200}, {"startedAtMs": 2500}) == 1.2

    cmds = OpenCommands().seen("started", "t1", command_item(), now=100.0)
    assert cmds.items[0].started_at == 100.0
    cmds = cmds.seen("started", "t1", command_item(), now=150.0)
    assert cmds.items[0].started_at == 100.0
    cmds = cmds.seen("started", "t1", command_item(), started_at=42.0, now=160.0)
    assert cmds.items[0].started_at == 42.0


async def test_session_records_command_started_at_from_params_and_clock(tmp_path: Path) -> None:
    timers = ManualTimers()
    harness = await start(tmp_path, clock=clock_over(timers))
    try:
        turn = await send(harness, "run")
        await harness.turn_started(1)
        harness.server.emit(
            "item/started",
            {
                "threadId": harness.server.thread_id,
                "turnId": harness.server.current_turn,
                "startedAtMs": 12_500,
                "item": command_item("call-ts"),
            },
        )
        harness.server.emit(
            "item/started",
            {
                "threadId": harness.server.thread_id,
                "turnId": harness.server.current_turn,
                "item": command_item("call-clock"),
            },
        )
        harness.probe.spawn(5001, "sleep 3917")
        harness.server.complete()
        _ = await asyncio.wait_for(turn.outcome(), 2)
        by_id = {item.item_id: item for item in harness.session.background_work().items}
        assert by_id["call-ts"].started_at == 12.5
        assert by_id["call-clock"].started_at == timers.now().timestamp()
    finally:
        await stop(harness)
