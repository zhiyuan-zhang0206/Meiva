import asyncio
import json
from datetime import timedelta
from pathlib import Path

import pytest

from base.api_contracts.harness.arp.events import ToolUse, TurnCompleted
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.manual_timers import ManualTimers
from base.lm.harness.antigravity.tests.support import release_timer, start, write_summaries
from base.lm.harness.antigravity.transcript.snapshot import transcript_path
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.session import BackgroundKind

_SID = "conv-acp"
_TASK = f"{_SID}/task-2"
_IDLE = "CASCADE_RUN_STATUS_IDLE"
_RUNNING = "CORTEX_STEP_STATUS_RUNNING"


def _steps(tmp_path: Path, step: dict[str, object]) -> None:
    # Atomically replace the fixture so a poll can observe either valid snapshot.
    staged = tmp_path / "next-steps.json"
    _ = staged.write_text(json.dumps([step]))
    _ = staged.replace(tmp_path / "steps.json")


@pytest.mark.parametrize("returned", [False, True], ids=["due", "returned"])
async def test_deliver_writes_on_same_peer_with_due_or_returned_timer(
    tmp_path: Path,
    returned: bool,
) -> None:
    wall = ManualTimers()
    fire_time = wall.now() + timedelta(seconds=5)
    clock = Clock(ClockConfig("UTC", "UTC"), timers=SYSTEM_TIMERS, now=wall.now)
    harness = await start(tmp_path, clock=clock)
    try:
        session = harness.session
        pid = session.cli_pid
        await session.deliver([HarnessInput.of("timer", "background")])
        arm = await harness.wait_for_type(TurnCompleted)
        _steps(
            tmp_path,
            {
                "type": "CORTEX_STEP_TYPE_GENERIC",
                "status": _RUNNING,
                "taskDetails": {"id": _TASK, "movedToBackgroundAt": wall.now().isoformat()},
                "generic": {
                    "result": {
                        "payload": {
                            "@type": "type.googleapis.com/exa.cortex.core.tools.Schedule",
                            "mode": "timer",
                            "fireTime": fire_time.isoformat(),
                        }
                    }
                },
            },
        )
        write_summaries(tmp_path, {_SID: {"status": _IDLE, "backgroundTaskCount": 1}})
        _ = await harness.wait_for_work(
            lambda items: any(i.kind is BackgroundKind.SCHEDULE for i in items)
        )
        wall.advance(6)
        if returned:
            _ = await release_timer(harness)
            write_summaries(
                tmp_path,
                {
                    _SID: {
                        "status": "CASCADE_RUN_STATUS_RUNNING",
                        "notFullyIdle": True,
                    }
                },
            )
            _ = await harness.wait_for_work(
                lambda items: any(i.item_id == "unverified" for i in items)
            )

        # The background reply stays withheld on the fake peer. A successful
        # flush and a second frame during that interval prove write admission.
        async with asyncio.timeout(2):
            await session.deliver([HarnessInput.of("next", "next")])
            _ = await harness.wait_for_prompts(2)
        wall.advance(60)
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.turn_id != arm.turn_id)
        assert (done.text, done.generation) == ("OK", arm.generation)
        assert pid is not None and session.cli_pid == pid
        assert not (tmp_path / "release").exists()
    finally:
        await harness.stop()


async def test_cancel_clears_native_background_command_with_stale_running_transcript(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        session = harness.session
        await session.deliver([HarnessInput.of("first", "next")])
        _ = await harness.wait_for_type(TurnCompleted)
        pid = session.cli_pid
        record = transcript_path(_SID, home=harness.home)
        assert record is not None
        with record.open("a", encoding="utf-8") as handle:
            _ = handle.write(
                json.dumps(
                    {
                        "type": "GENERIC",
                        "status": "RUNNING",
                        "step_index": 2,
                        "content": f"Tool is running as a background task with task id: {_TASK}",
                    }
                )
                + "\n"
            )
        details = {"id": _TASK, "movedToBackgroundAt": "2026-12-30T06:00:28.127283Z"}
        _steps(
            tmp_path,
            {
                "type": "CORTEX_STEP_TYPE_GENERIC",
                "status": _RUNNING,
                "taskDetails": details,
                "generic": {"args": {"CommandLine": "sleep 15"}},
            },
        )
        write_summaries(tmp_path, {_SID: {"status": _IDLE, "backgroundTaskCount": 1}})
        [command] = await harness.wait_for_work(
            lambda items: any(i.kind is BackgroundKind.COMMAND for i in items)
        )
        assert (command.item_id, command.description) == (_TASK, "sleep 15")

        await session.deliver([HarnessInput.of("second", "hold")])
        _ = await harness.wait_for_type(ToolUse)
        async with asyncio.TaskGroup() as group:
            _ = group.create_task(session.interrupt())
            await harness.wait_for_method("session/cancel")
            # Keep the preceding positive summary to exercise the read race.
            _steps(
                tmp_path,
                {
                    "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
                    "status": "CORTEX_STEP_STATUS_CANCELED",
                    "taskDetails": details,
                    "runCommand": {"commandLine": "sleep 15", "exitCode": -1},
                },
            )
        _ = await harness.wait_for_type(TurnCompleted, lambda e: e.interrupted)
        assert await harness.wait_for_work(lambda items: not items) == ()
        assert _TASK in record.read_text() and '"status": "RUNNING"' in record.read_text()
        assert session.cli_pid == pid
    finally:
        await harness.stop()
