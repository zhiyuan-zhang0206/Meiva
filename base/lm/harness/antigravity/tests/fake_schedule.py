"""Held-prompt timed `schedule` scenario reproducing agy 1.6.4 ACP behavior."""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from pathlib import Path

from base.lm.harness.antigravity.tests.fake_wire import (
    SID,
    STAMP,
    after_release,
    frame,
    message,
    record,
    update,
)


def _trajectory_step(row: Mapping[str, object]) -> dict[str, object]:
    kind = str(row.get("type") or "")
    status = str(row.get("status") or "DONE")
    return {
        "type": f"CORTEX_STEP_TYPE_{kind}",
        "status": f"CORTEX_STEP_STATUS_{status}",
    }


class HeldScheduleState:
    """Reproduces agy 1.6.4 keeping `session/prompt` open while a timed `schedule` runs."""

    def __init__(self, transcript: Path) -> None:
        self.transcript = transcript
        self.lock = threading.Lock()
        self.open_request: int | None = None
        self.open_usage: dict[str, int] | None = None
        self.timer_step: int | None = None
        self.timer_tool_id: str | None = None
        self.timer_task_id: str | None = None
        self.timer_params: dict[str, object] | None = None
        self.timer_active = False
        self.running = False
        self.rows: list[dict[str, object]] = []

    def append_row(self, row: dict[str, object]) -> int:
        with self.lock:
            step = len(self.rows)
            stamped = {"step_index": step, **row}
            self.rows.append(stamped)
            record(self.transcript, stamped)
            return step

    def set_row_status(self, step: int, status: str) -> None:
        with self.lock:
            if 0 <= step < len(self.rows):
                self.rows[step] = {**self.rows[step], "status": status}

    def _timer_fields(self, status: object) -> dict[str, object]:
        fired = status == "DONE"
        payload = {
            "@type": "type.googleapis.com/exa.cortex.core.tools.Schedule",
            "mode": "timer",
            **({"outcome": "fired"} if fired else {"fireTime": "2026-12-30T06:00:00Z"}),
        }
        return {
            "taskDetails": {
                "id": self.timer_task_id,
                "title": "held timer",
                "movedToBackgroundAt": STAMP,
            },
            "metadata": {"toolCall": {"id": self.timer_tool_id, "name": "schedule"}},
            "generic": {"result": {"payload": payload}},
        }

    def _steps(self) -> list[dict[str, object]]:
        steps = [_trajectory_step(row) for row in self.rows]
        if self.timer_step is not None:
            steps[self.timer_step].update(
                self._timer_fields(self.rows[self.timer_step].get("status"))
            )
        return steps

    def trajectory_bytes(self) -> bytes:
        with self.lock:
            steps = self._steps()
            status = "CASCADE_RUN_STATUS_RUNNING" if self.running else "CASCADE_RUN_STATUS_IDLE"
            payload = {
                "status": status,
                "numTotalSteps": len(steps),
                "trajectory": {"steps": steps},
            }
        return json.dumps(payload).encode()

    def summaries_bytes(self) -> bytes:
        with self.lock:
            summary: dict[str, object] = {
                "status": "CASCADE_RUN_STATUS_RUNNING"
                if self.running
                else "CASCADE_RUN_STATUS_IDLE",
                "stepCount": len(self.rows),
            }
            if self.timer_active:
                summary.update({"backgroundTaskCount": 1, "notFullyIdle": True})
        return json.dumps({"trajectorySummaries": {SID: summary}}).encode()

    def steps_bytes(self, offset: int) -> bytes:
        with self.lock:
            return json.dumps({"steps": self._steps()[offset:]}).encode()

    def _supersede_open(self) -> None:
        with self.lock:
            request, usage = self.open_request, self.open_usage
            self.open_request = None
            self.open_usage = None
        if request is not None:
            fields: dict[str, object] = {"stopReason": "end_turn"}
            if usage is not None:
                fields["usage"] = usage
            frame({"id": request, "result": fields})

    def arm(self, request: int, command: str) -> None:
        duration = 60 if "long" in command else 20
        prompt_text = "ping-held"
        self.append_row(
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "content": f"<USER_REQUEST>\n{command}\n</USER_REQUEST>",
            }
        )
        with self.lock:
            self.running = True
        params: dict[str, object] = {"DurationSeconds": duration, "Prompt": prompt_text}
        if "slow-tool" in command:
            self._arm_with_slow_tool(request, params)
            return
        usage_plan = {"inputTokens": 100, "cachedReadTokens": 0, "outputTokens": 10}
        self.append_row(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "input_tokens": 100,
                "cache_read_tokens": 0,
                "output_tokens": 10,
                "tool_calls": [{"name": "schedule", "args": params}],
            }
        )
        update(
            "tool_call",
            toolCallId="sched-held",
            name="schedule",
            args=params,
            status="in_progress",
            rawInput=params,
        )
        step = self._append_running_timer(params, with_banner="structured-only" not in command)
        if "gap" in command:
            with self.lock:
                self.rows.append(
                    {"step_index": len(self.rows), "type": "EPHEMERAL_INTERNAL", "status": "DONE"}
                )
        self.append_row(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "input_tokens": 20,
                "cache_read_tokens": 80,
                "output_tokens": 5,
                "content": "armed",
            }
        )
        message("armed")
        update("usage_update", used=105, size=1000)
        with self.lock:
            self.timer_step = step
            self.timer_tool_id = "sched-held"
            self.timer_task_id = f"{SID}/task-{step}"
            self.timer_params = params
            self.timer_active = True
            self.open_request = request
            self.open_usage = {
                "inputTokens": usage_plan["inputTokens"] + 20,
                "cachedReadTokens": 80,
                "outputTokens": 15,
            }
            self.running = False
        Path("held-armed").touch()
        after_release(Path("fire-held-timer"), self.fire_timer)

    def _arm_with_slow_tool(self, request: int, params: dict[str, object]) -> None:
        self.append_row(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "input_tokens": 100,
                "cache_read_tokens": 0,
                "output_tokens": 10,
                "tool_calls": [
                    {"name": "schedule", "args": params},
                    {"name": "run_command", "args": {"CommandLine": "sleep 30"}},
                ],
            }
        )
        update(
            "tool_call",
            toolCallId="sched-held",
            name="schedule",
            args=params,
            status="in_progress",
            rawInput=params,
        )
        step = self._append_running_timer(params)
        cmd_step = self.append_row(
            {
                "type": "GENERIC",
                "source": "MODEL",
                "status": "RUNNING",
                "content": f"Created At: {STAMP}\nRunning",
            }
        )
        update(
            "tool_call",
            toolCallId="fg-cmd",
            name="run_command",
            status="in_progress",
            rawInput={"CommandLine": "sleep 30"},
        )
        with self.lock:
            self.timer_step = step
            self.timer_tool_id = "sched-held"
            self.timer_task_id = f"{SID}/task-{step}"
            self.timer_params = params
            self.timer_active = True
            self.open_request = request
            self.running = True
        Path("held-slow-running").touch()

        def finish_cmd() -> None:
            self.set_row_status(cmd_step, "DONE")
            update("tool_call_update", toolCallId="fg-cmd", status="completed", rawOutput="done")
            self.append_row(
                {
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "status": "DONE",
                    "input_tokens": 20,
                    "cache_read_tokens": 80,
                    "output_tokens": 5,
                    "content": "armed",
                }
            )
            message("armed")
            update("usage_update", used=105, size=1000)
            with self.lock:
                self.open_usage = {"inputTokens": 120, "cachedReadTokens": 80, "outputTokens": 15}
                self.running = False

        after_release(Path("finish-slow-cmd"), finish_cmd)

    def _append_running_timer(self, params: dict[str, object], *, with_banner: bool = True) -> int:
        step = len(self.rows)
        task_id = f"{SID}/task-{step}"
        content = (
            (
                f"Created At: {STAMP}\n"
                f"Tool is running as a background task with task id: {task_id}\n"
                f"Task Description: Timer: {params['DurationSeconds']}s, Prompt: {params['Prompt']}\n"
            )
            if with_banner
            else "Timer running"
        )

        return self.append_row(
            {"type": "GENERIC", "source": "MODEL", "status": "RUNNING", "content": content}
        )

    def followup(self, request: int, command: str) -> None:
        self._supersede_open()
        self.append_row(
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "content": f"<USER_REQUEST>\n{command}\n</USER_REQUEST>",
            }
        )
        with self.lock:
            self.running = True
        if command == "held-kill":
            self._kill_timer(request)
            return
        if command == "held-slow":
            self._slow_followup(request)
            return
        reply = "hello-while-armed"
        self.append_row(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "input_tokens": 30,
                "cache_read_tokens": 90,
                "output_tokens": 7,
                "content": reply,
            }
        )
        message(reply)
        update("usage_update", used=127, size=1000)
        with self.lock:
            still_armed = self.timer_active
            if still_armed:
                self.open_request = request
                self.open_usage = {"inputTokens": 30, "cachedReadTokens": 90, "outputTokens": 7}
            self.running = False
        if not still_armed:
            frame(
                {
                    "id": request,
                    "result": {
                        "stopReason": "end_turn",
                        "usage": {"inputTokens": 30, "cachedReadTokens": 90, "outputTokens": 7},
                    },
                }
            )

    def _slow_followup(self, request: int) -> None:
        self.append_row(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "input_tokens": 10,
                "cache_read_tokens": 10,
                "output_tokens": 5,
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "sleep 30"}}],
            }
        )
        update(
            "tool_call",
            toolCallId="fg-cmd-2",
            name="run_command",
            status="in_progress",
            rawInput={"CommandLine": "sleep 30"},
        )
        self.append_row(
            {
                "type": "GENERIC",
                "source": "MODEL",
                "status": "RUNNING",
                "content": f"Created At: {STAMP}\nRunning",
            }
        )
        with self.lock:
            self.open_request = request
            self.running = True
        Path("held-followup-running").touch()

    def _kill_timer(self, request: int) -> None:
        with self.lock:
            task_id = self.timer_task_id
            tool_id = self.timer_tool_id
            timer_step = self.timer_step
            params = self.timer_params
            self.timer_active = False
        assert task_id is not None and tool_id is not None and params is not None
        kill_args: dict[str, object] = {"Action": "kill", "TaskId": task_id}
        self.append_row(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "input_tokens": 15,
                "cache_read_tokens": 80,
                "output_tokens": 8,
                "tool_calls": [{"name": "manage_task", "args": kill_args}],
            }
        )
        update(
            "tool_call",
            toolCallId="kill-held",
            name="manage_task",
            args=kill_args,
            status="completed",
            rawInput=kill_args,
        )
        if timer_step is not None:
            self.set_row_status(timer_step, "DONE")
        update(
            "tool_call_update",
            toolCallId=tool_id,
            name="schedule",
            args=params,
            status="completed",
            rawInput=params,
        )
        self.append_row(
            {
                "type": "GENERIC",
                "source": "MODEL",
                "status": "DONE",
                "content": f'Created At: {STAMP}\nCompleted At: {STAMP}\nTask "{task_id}" cancelled.',
            }
        )
        self.append_row(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "input_tokens": 12,
                "cache_read_tokens": 85,
                "output_tokens": 4,
                "content": "killed",
            }
        )
        message("killed")
        update("usage_update", used=116, size=1000)
        with self.lock:
            self.running = False
        frame(
            {
                "id": request,
                "result": {
                    "stopReason": "end_turn",
                    "usage": {"inputTokens": 27, "cachedReadTokens": 165, "outputTokens": 12},
                },
            }
        )

    def fire_timer(self) -> None:
        with self.lock:
            if not self.timer_active:
                return
            task_id = self.timer_task_id
            tool_id = self.timer_tool_id
            timer_step = self.timer_step
            params = self.timer_params
            request = self.open_request
            prev_usage = self.open_usage or {
                "inputTokens": 0,
                "cachedReadTokens": 0,
                "outputTokens": 0,
            }
            self.timer_active = False
            self.open_request = None
            self.open_usage = None
            self.running = True
        assert task_id is not None and tool_id is not None and params is not None
        if timer_step is not None:
            self.set_row_status(timer_step, "DONE")
        update(
            "tool_call_update",
            toolCallId=tool_id,
            name="schedule",
            args=params,
            status="completed",
            rawInput=params,
        )
        self.append_row(
            {
                "type": "SYSTEM_MESSAGE",
                "source": "SYSTEM",
                "status": "DONE",
                "content": (
                    "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
                    "It is provided by the system as important information to pay attention to.\n\n"
                    f"<SYSTEM_MESSAGE>\n[Message] timestamp={STAMP} sender={task_id} "
                    f"priority=MESSAGE_PRIORITY_HIGH content={params['Prompt']}\n</SYSTEM_MESSAGE>"
                ),
            }
        )
        self.append_row(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "input_tokens": 11,
                "cache_read_tokens": 90,
                "output_tokens": 6,
                "content": "woken",
            }
        )
        message("\n\nwoken")
        combined = {
            "inputTokens": prev_usage["inputTokens"] + 11,
            "cachedReadTokens": prev_usage["cachedReadTokens"] + 90,
            "outputTokens": prev_usage["outputTokens"] + 6,
        }
        update("usage_update", used=127, size=1000)
        with self.lock:
            self.running = False
        if request is not None:
            frame({"id": request, "result": {"stopReason": "end_turn", "usage": combined}})

    def cancel(self) -> None:
        with self.lock:
            tool_id = self.timer_tool_id
            timer_step = self.timer_step
            params = self.timer_params
            request = self.open_request
            usage = self.open_usage
            self.timer_active = False
            self.open_request = None
            self.open_usage = None
            self.running = False
        if timer_step is not None:
            self.set_row_status(timer_step, "DONE")
        if tool_id is not None:
            update(
                "tool_call_update",
                toolCallId=tool_id,
                name="schedule",
                status="failed",
                title="Run schedule",
            )
        if request is not None:
            fields: dict[str, object] = {"stopReason": "cancelled"}
            if usage is not None:
                fields["usage"] = usage
            frame({"id": request, "result": fields})
        if tool_id is not None and params is not None:
            update(
                "tool_call_update",
                toolCallId=tool_id,
                name="schedule",
                args=params,
                status="completed",
                rawInput=params,
            )
