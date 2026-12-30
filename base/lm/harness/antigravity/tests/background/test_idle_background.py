from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path

from base.api_contracts.harness.arp.events import (
    AssistantText,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
)
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.manual_timers import ManualTimers
from base.lm.harness.antigravity.tests.support import (
    start,
    write_summaries,
)
from base.lm.harness.antigravity.transcript.snapshot import transcript_path
from base.lm.harness.delivery import HarnessInput


async def test_native_reply_arming_a_future_timer_allows_foreground_input(tmp_path: Path) -> None:
    wall = ManualTimers()
    clock = Clock(ClockConfig("UTC", "UTC"), timers=SYSTEM_TIMERS, now=wall.now)
    harness = await start(tmp_path, clock=clock)
    try:
        session = harness.session
        await session.deliver([HarnessInput.of("init", "next")])
        initial = await harness.wait_for_type(TurnCompleted)
        sid = session.session_id
        assert sid is not None
        record = transcript_path(sid, home=harness.home)
        assert record is not None
        base = len(session.transcript().rows)
        task_id = f"{sid}/task-{base + 2}"
        planner = _planner_call(
            base + 1, ("schedule", {"DurationSeconds": "6360", "Prompt": '"check later"'})
        )
        reply = {**_planner_call(base + 3), "content": "OK"}
        _append_jsonl(
            record,
            _wake_row(base, f"{sid}/task-0", "initial wake"),
            planner,
            _timer_launch_row(base + 2, task_id, "check later", duration_seconds=6360),
            reply,
        )
        fire_time = wall.now() + timedelta(seconds=6360)
        _ = (tmp_path / "steps.json").write_text(
            json.dumps(
                [
                    {
                        "status": "CORTEX_STEP_STATUS_RUNNING",
                        "taskDetails": {
                            "id": task_id,
                            "movedToBackgroundAt": wall.now().isoformat(),
                        },
                        "generic": {
                            "result": {
                                "payload": {
                                    "@type": "type.googleapis.com/exa.cortex.core.tools.Schedule",
                                    "mode": "timer",
                                    "fireTime": fire_time.isoformat(),
                                }
                            }
                        },
                    }
                ]
            )
        )
        write_summaries(
            tmp_path, {sid: {"status": "CASCADE_RUN_STATUS_IDLE", "backgroundTaskCount": 1}}
        )
        [timer] = await harness.wait_for_work(
            lambda items: [item.item_id for item in items] == [task_id]
        )
        assert (timer.item_id, timer.scheduled_at) == (task_id, wall.now().timestamp() + 6360)

        async with asyncio.timeout(3):
            await session.deliver([HarnessInput.of("followup", "next")])
            start_event = await harness.wait_for_type(
                TurnStarted, lambda e: e.origin is TurnOrigin.INPUT and e.keys == ("followup",)
            )
            _ = await harness.wait_for_prompts(2)
            done = await harness.wait_for_type(
                TurnCompleted, lambda e: e.turn_id == start_event.turn_id
            )
        assert done.text == "OK" and not done.usage_uncertain
        assert done.generation == initial.generation
        assert [
            e.text
            for e in harness.events
            if isinstance(e, AssistantText) and e.turn_id == done.turn_id
        ] == ["OK"]
        assert session.background_work().items == (timer,)

    finally:
        await harness.stop()


def _append_jsonl(path: Path, *rows: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            _ = handle.write(json.dumps(row) + "\n")


def _planner_call(step: int, *calls: tuple[str, dict[str, object]]) -> dict[str, object]:
    return {
        "step_index": step,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "DONE",
        "input_tokens": 10,
        "cache_read_tokens": 0,
        "output_tokens": 5,
        "tool_calls": [{"name": name, "args": args} for name, args in calls],
    }


def _timer_launch_row(
    step: int, task_id: str, prompt: str, *, duration_seconds: int = 1500
) -> dict[str, object]:
    return {
        "step_index": step,
        "type": "GENERIC",
        "source": "MODEL",
        "status": "RUNNING",
        "content": (
            "Created At: 2026-12-27T01:33:00+08:00\n"
            f"Tool is running as a background task with task id: {task_id}\n"
            f"Task Description: Timer: {duration_seconds}s, Prompt: {prompt}\n"
        ),
    }


def _wake_row(step: int, sender: str, content: str) -> dict[str, object]:
    return {
        "step_index": step,
        "type": "SYSTEM_MESSAGE",
        "source": "SYSTEM",
        "status": "DONE",
        "content": (
            "<SYSTEM_MESSAGE>\n"
            f"[Message] timestamp=2026-12-27T01:30:00Z sender={sender} "
            f"priority=MESSAGE_PRIORITY_HIGH content={content}\n"
            "</SYSTEM_MESSAGE>"
        ),
    }
