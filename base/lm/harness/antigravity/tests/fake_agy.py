"""A stdio ACP peer with explicit release gates for asynchronous provider events."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.tests.fake_idle import (
    delegate_prompt,
    prepare_idle,
    replay_late_idle_echo,
)
from base.lm.harness.antigravity.tests.fake_replay import replay_prompt
from base.lm.harness.antigravity.tests.fake_wire import (
    SID,
    STAMP,
    USAGE,
    after_release,
    background_notice,
    compact_command,
    declare_child,
    fork_session,
    frame,
    initialize_result,
    message,
    planner_row,
    reactive_exit,
    reactive_reply,
    record,
    record_user_input,
    result,
    transcript_file,
    update,
)


def steps_after(request: object) -> bytes:
    if (body := Path("steps-body")).exists():
        return body.read_bytes()
    Path("steps-read").touch()
    offset = request.get("stepOffset") if is_object_dict(request) else None
    file = Path("steps.json")
    steps: object = object_of(json.loads, file.read_text()) if file.exists() else list[object]()
    if type(offset) is not int or not is_object_list(steps):
        raise ValueError("unexpected step request")
    return json.dumps({"steps": steps[offset:]}).encode()


class LocalRPC(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        if self.headers.get("X-Codeium-Csrf-Token") != os.environ.get(
            "ANTIGRAVITY_SERVER_CSRF_TOKEN"
        ):
            self.send_error(403)
            return
        if self.path.endswith("/GetAllCascadeTrajectories"):
            fixture = Path("trajectories.json")
            payload = fixture.read_bytes() if fixture.exists() else b'{"trajectorySummaries":{}}'
        elif self.path.endswith("/GetCascadeTrajectory"):
            request = object_of(json.loads, self.rfile.read(int(self.headers["Content-Length"])))
            target = request.get("cascadeId") if is_object_dict(request) else None
            if not isinstance(target, str):
                self.send_error(400)
                return
            control = Path("rpc-control")
            if control.is_dir():
                (control / f"seen-{target}").touch()
                if (control / f"block-{target}").exists():
                    gate = threading.Event()
                    after_release(control / f"release-{target}", gate.set)
                    _ = gate.wait(10)
                parent = control / f"parent-after-{target}"
                if parent.exists():
                    _ = parent.replace("trajectory.json")
            fixture = Path("trajectory.json" if target == SID else f"trajectory-{target}.json")
            payload = (
                fixture.read_bytes()
                if fixture.exists()
                else b'{"status":"CASCADE_RUN_STATUS_IDLE","trajectory":{}}'
            )
        elif self.path.endswith("/GetCascadeTrajectorySteps"):
            request = object_of(json.loads, self.rfile.read(int(self.headers["Content-Length"])))
            payload = steps_after(request)
        else:
            payload = b"{}"
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            _ = self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        pass


def finish_steer(request: int, transcript: Path) -> None:
    record(transcript, planner_row("ORIGINAL_DONE\nSTEER_DONE"))
    if "--test-early-command-result" not in sys.argv:
        update("tool_call_update", toolCallId="tool-1", status="completed", rawOutput="WORK_DONE")
    message("ORIGINAL_DONE\n")
    message("STEER_DONE")
    result(request)


def finish_timer_steer(request: int, transcript: Path) -> None:
    if "--test-terminal-before-steer" in sys.argv:
        record(transcript, {**planner_row("STEER_DONE", tokens=25), "output_tokens": 4})
        message("STEER_DONE")
        frame(
            {
                "id": request,
                "result": {
                    "stopReason": "end_turn",
                    "usage": {
                        **USAGE,
                        "inputTokens": 25,
                        "outputTokens": 4,
                    },
                },
            }
        )
        return
    finish_background(transcript, early_notice=True, early_planner=False)
    record(transcript, planner_row("STEER_DONE"))
    message("STEER_DONE")
    result(request)


def finish_background(transcript: Path, early_notice: bool, early_planner: bool) -> None:
    if not early_notice:
        background_notice(transcript)
    missing_tail = "--test-missing-background-planner" in sys.argv
    if not early_planner and not missing_tail:
        record(transcript, planner_row("BACKGROUND", tokens=237))
    if "--test-interleaved-chunks" in sys.argv:
        message("BACKGROUND")
        message("GROUND")
    else:
        message("BACK")
        if not missing_tail:
            message("GROUND")
    frame({"id": "collision-receipt", "method": "test/frame_barrier"})
    Path("background-sent").touch()


def trigger_background(transcript: Path) -> None:
    early_planner = "--test-background-row-first" in sys.argv
    early_notice = early_planner or "--test-early-hub" in sys.argv
    if early_notice:
        background_notice(transcript)
    if early_planner:
        record(transcript, planner_row("BACKGROUND", tokens=237))
    if "--test-four-minute-timer" in sys.argv:
        update(
            "tool_call_update",
            toolCallId="timer",
            status="completed",
            rawOutput="Timer cancelled early: its early-termination condition (any) was met by a message from user.",
        )
    else:
        update("tool_call_update", toolCallId="timer", status="completed")
    after_release(
        Path("release"), lambda: finish_background(transcript, early_notice, early_planner)
    )


def resumed_prompt(transcript: Path, request: int) -> None:
    message("REPLAYED_OLD_TEXT")
    message("MEIVA_DISPLAY_TO_USER\nOld native reply")
    update("usage_update", used=3, size=10)
    reply = "MEIVA_DISPLAY_TO_USER\nFresh reply"
    record(transcript, {**planner_row(reply, tokens=220), "created_at": STAMP})
    message(reply)
    result(request, usage=False)


def resumed_command_completion(transcript: Path, request: int, command: str) -> None:
    message("REPLAYED_OLD_TEXT")
    message("MEIVA_DISPLAY_TO_USER\nOld native reply")
    task_id = SID + "/task-2893"
    counts = (
        (7115, 308503, 1657),
        (4306, 315151, 1076),
        (2953, 319455, 495),
        (2334, 322406, 614),
        (2319, 324738, 373),
        (3395, 325008, 850),
        (5674, 328401, 600),
        (3715, 334073, 947),
        (2213, 337786, 292),
        (3479, 337950, 4220),
        (4675, 341427, 679),
    )
    unresolved = command == "unresolved-attribution"
    reply = "MEIVA_DISPLAY_TO_USER\nFresh multi-step reply"
    for index, (uncached, cached, output) in enumerate(counts):
        if index == 1 and not unresolved:
            record(
                transcript,
                {
                    "step_index": 2893,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "status": "RUNNING",
                    "content": f"Created At: {STAMP}\nTool is running as a background task with task id: {task_id}\nTask Description: sanitized",
                },
            )
        if index == 6:
            record(
                transcript,
                {
                    "type": "SYSTEM_MESSAGE",
                    "content": f'[Message] timestamp={STAMP} sender={task_id} priority=MESSAGE_PRIORITY_HIGH content=Task id "{task_id}" finished with result:\nCommand exited with code 0.',
                },
            )
        final = index == len(counts) - 1
        if final and unresolved:
            reply = "AMBIGUOUS REPLY"
        row = {
            **planner_row(reply if final else None, tokens=uncached),
            "cache_read_tokens": cached,
            "output_tokens": output,
        }
        if not final:
            args = {"CommandLine": f"echo step-{index}"}
            row["tool_calls"] = [{"name": "run_command", "args": args}]
            update("tool_call", toolCallId=f"step-{index}", name="run_command", rawInput=args)
            update("tool_call_update", toolCallId=f"step-{index}", status="completed")
        record(transcript, row)
    message(reply)
    usage = {
        "inputTokens": sum(row[0] for row in counts),
        "cachedReadTokens": sum(row[1] for row in counts),
        "outputTokens": sum(row[2] for row in counts),
    }
    frame({"id": request, "result": {"stopReason": "end_turn", "usage": usage}})

    if unresolved:
        frame({"id": "unresolved-stop", "method": "test/frame_barrier"})
        after_release(
            Path("release-native"),
            lambda: send_late_native(transcript, with_tool=Path("include-native-tool").exists()),
        )


def record_native_tool(transcript: Path, tool_id: str | None = "native-tool") -> None:
    args = {"CommandLine": "echo native"}
    record(
        transcript,
        {
            **planner_row(None, tokens=125),
            "tool_calls": [{"name": "run_command", "args": args}],
        },
    )
    if tool_id is not None:
        update("tool_call", toolCallId=tool_id, name="run_command", rawInput=args)
        update("tool_call_update", toolCallId=tool_id, status="completed")


def send_late_native(transcript: Path, *, with_tool: bool = False) -> None:
    reply = "OK" if "--test-native-same-text" in sys.argv else "LATE NATIVE REPLY"
    if with_tool:
        record_native_tool(transcript)
    if "--test-native-same-tool" in sys.argv:
        record_native_tool(transcript, None)
    record(transcript, planner_row(reply, tokens=237))
    if not Path("delay-native-frame").exists():
        message(reply)
        update("usage_update", used=2, size=10)
        frame({"id": "collision-receipt", "method": "test/frame_barrier"})
    _ = Path("native-written").write_text(str(os.getpid()))


def child_overlap(transcript: Path, request: int, command: str) -> None:
    foreground = planner_row("FOREGROUND")
    if command == "child-no-usage-incomplete":
        del foreground["output_tokens"]
    record(transcript, foreground)
    background_notice(transcript)
    deferred = command == "child-deferred"
    if not deferred:
        record(transcript, planner_row("CHILD CALLBACK", tokens=237))
    message("FOREGROUND")
    if command in {"child-late", "child-deferred"}:
        result(request)

        def deliver_child() -> None:
            if deferred:
                record(transcript, planner_row("CHILD CALLBACK", tokens=237))
            message("CHILD CALLBACK")
            update("usage_update", used=2, size=10)
            Path("child-frame-sent").touch()

        after_release(Path("release"), deliver_child)
        return
    message("CHILD CALLBACK")
    result(request, usage=not command.startswith("child-no-usage"))


def textless_prompt(transcript: Path, request: int, command: str) -> None:
    message("REPLAYED_OLD_TEXT")
    planner = planner_row("")
    if command == "textless-no-planner-usage":
        del planner["output_tokens"]
    else:
        planner["output_tokens"] = 0
    record(transcript, planner)
    frame(
        {
            "id": request,
            "result": {
                "stopReason": "end_turn",
                "usage": {"inputTokens": 10, "outputTokens": 0},
            },
        }
    )


def cancel_prompt(transcript: Path, request: int) -> None:
    if "--test-cancel-partial" in sys.argv:
        message("REPLAYED_OLD_TEXT")
        record(transcript, planner_row("VISIBLE PARTIAL"))
        message("VISIBLE PARTIAL")
    result(request, "cancelled", usage=False)


def ambiguous_foreground(transcript: Path, request: int, *, foreground_first: bool) -> None:
    record_native_tool(transcript)
    texts = ("OK", "LATE NATIVE REPLY")
    for text in texts if foreground_first else reversed(texts):
        record(transcript, planner_row(text))
    message("O")
    message("LATE NATIVE REPLY")
    message("K")
    result(request)


def reply_with_delayed_planner(transcript: Path, request: int, timing: str) -> None:
    if timing.startswith("usage-tie-"):
        ambiguous_foreground(
            transcript, request, foreground_first=timing.endswith("-foreground-first")
        )
        return
    record_native_tool(transcript)
    record(transcript, planner_row("LATE NATIVE REPLY", tokens=237))
    if timing == "delayed-planner-early":
        message("LATE NATIVE REPLY")
    message("O")
    if timing == "delayed-planner-interleaved":
        message("LATE NATIVE REPLY")
    message("K")
    if timing == "delayed-planner-trailing":
        message("LATE NATIVE REPLY")
    result(request)
    frame({"id": "collision-receipt", "method": "test/sync", "params": {}})

    def write_foreground() -> None:
        if timing == "delayed-planner":
            message("LATE NATIVE REPLY")
        record(transcript, planner_row("OK"))
        update("usage_update", used=2, size=10)

    after_release(Path("release-foreground"), write_foreground)


def foreground_with_preamble(transcript: Path, request: int) -> None:
    record(
        transcript,
        {
            **planner_row("Working"),
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo foreground"}}],
        },
    )
    message("Working")
    record(transcript, planner_row("OK"))
    message("O")
    message("K")
    frame(
        {
            "id": request,
            "result": {
                "stopReason": "end_turn",
                "usage": {"inputTokens": 20, "cachedReadTokens": 60, "outputTokens": 6},
            },
        }
    )


def fresh_prompt(transcript: Path, request: int, command: str) -> None:
    case, reason = command.split(":", 1)
    if case == "fresh-tool":
        record(
            transcript,
            {
                **planner_row(None),
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "sleep 8"}}],
            },
        )
        beginning_of_tool()
        update("tool_call_update", toolCallId="tool-1", status="completed", rawOutput="WORK_DONE")
    if case == "fresh-textless":
        record(transcript, {**planner_row(None), "output_tokens": 0})
    else:
        record(transcript, planner_row("ACTUAL_FRESH", tokens=210))
        if case != "fresh-record-only":
            message("ACTUAL_FRESH")
    result(request, reason, usage=False)


def plain_prompt(transcript: Path, request: int, command: str) -> None:
    if command.startswith("replay-"):
        replay_prompt(transcript, request, command.removeprefix("replay-"))
        return
    if command in {"resumed-command-completion", "unresolved-attribution"}:
        resumed_command_completion(transcript, request, command)
        return
    if command == "resumed":
        resumed_prompt(transcript, request)
        return
    if command.startswith("child-") and command != "child-seed":
        child_overlap(transcript, request, command)
        return
    if command.startswith("textless"):
        textless_prompt(transcript, request, command)
        return
    followup_prompt(transcript, request, command)


def followup_prompt(transcript: Path, request: int, command: str) -> None:
    if command.startswith("delegate-"):
        delegate_prompt(transcript, request, command.removeprefix("delegate-"))
        return
    if command.startswith("prepare-idle-"):
        prepare_idle(transcript, request, command.removeprefix("prepare-idle-"))
        return
    if command == "next-with-idle-echo":
        replay_late_idle_echo()
    if command == "child-seed":
        _ = declare_child(transcript)
    if command == "next-with-delayed-native-frame" and (
        Path("native-written").read_text() == str(os.getpid())
    ):
        message("LATE NATIVE REPLY")
        update("usage_update", used=2, size=10)
    if command == "late-native":
        send_late_native(transcript)
    if command == "tool-then-foreground":
        record_native_tool(transcript)
    if command == "foreground-preamble":
        foreground_with_preamble(transcript, request)
        return
    if command.startswith(("delayed-planner", "usage-tie-")):
        reply_with_delayed_planner(transcript, request, command)
        return
    if command == "same-text-without-planner":
        message("OK")
        update("usage_update", used=2, size=10)
        result(request)
        frame({"id": "foreground-stop", "method": "test/frame_barrier"})
        after_release(Path("write-foreground"), lambda: record(transcript, planner_row("OK")))
        return
    complete_followup(transcript, request, command)


def complete_followup(transcript: Path, request: int, command: str) -> None:
    if command == "/compact":
        compact_command(transcript, request)
        return
    if command == "same-tool":
        record_native_tool(transcript, "foreground-tool")
    native = command.startswith("native-")
    reply = "FOREGROUND" if native else "OK"
    record(transcript, planner_row(reply))
    message(reply)
    result(request, usage=command != "same-tool")
    if command == "idle-intervening":
        update("usage_update", used=2, size=10)
        frame({"id": "foreground-stop", "method": "test/frame_barrier"})
    if native:
        message(reply)
        update("usage_update", used=2, size=10)
        after_release(Path("release"), lambda: native_reply(transcript, command))


def native_reply(transcript: Path, command: str) -> None:
    reply = f"MEIVA_{command.removeprefix('native-')}_TO_USER\nTIMER_PURPLE"
    if command == "native-HIDE":
        reply = "MEIVA_HIDE_FROM_USER\nTIMER_PURPLE"
    background_notice(transcript)
    record(transcript, planner_row(reply, tokens=237))
    message(reply)
    update("usage_update", used=2, size=10)


def beginning_of_tool() -> None:
    update(
        "tool_call",
        toolCallId="tool-1",
        name="run_command",
        status="in_progress",
        rawInput={"CommandLine": "sleep 8"},
    )


def foreground_after_cancel(request: int) -> None:
    update("tool_call_update", toolCallId="tool-1", status="completed", rawOutput="STALE")
    update("tool_call", toolCallId="tool-2", name="run_command", status="completed")
    message("OK")
    result(request)


def foreground_multiple(transcript: Path, request: int) -> None:
    record(transcript, planner_row("FIRST"))
    message("FIRST")
    update("usage_update", used=10, size=1000)

    def finish() -> None:
        record(transcript, planner_row("TRUE FINAL", tokens=20))
        message("TRUE FINAL")
        frame(
            {
                "id": request,
                "result": {
                    "stopReason": "end_turn",
                    "usage": {
                        "inputTokens": 30,
                        "cachedReadTokens": 60,
                        "outputTokens": 6,
                    },
                },
            }
        )
        Path("front-result-sent").touch()

    after_release(Path("release-front-result"), finish)


def foreground_first(transcript: Path, request: int) -> None:
    if "--test-multi-planner" in sys.argv:
        foreground_multiple(transcript, request)
        return
    hold_prompt(transcript, "hold", request)
    update("tool_call_update", toolCallId="tool-1", status="completed", rawOutput="WORK_DONE")
    record(transcript, planner_row("FOREGROUND"))
    split = {"--test-interleaved-chunks", "--test-truncated-foreground"}
    message("FORE" if split.intersection(sys.argv) else "FOREGROUND")
    update("usage_update", used=50, size=1000)
    Path("foreground-sent").touch()
    after_release(
        Path("release-front-result"),
        lambda: frame(
            {
                "id": request,
                "result": {
                    "stopReason": "end_turn",
                    "usage": {"inputTokens": 20, "cachedReadTokens": 60, "outputTokens": 6},
                },
            }
        ),
    )


def hold_prompt(transcript: Path, command: str, request: int) -> None:
    if "--test-terminal-before-steer" in sys.argv:
        record(transcript, planner_row("FIRST_DONE"))
        message("FIRST_DONE")
        return
    if "--test-child" in sys.argv:
        child = subprocess.Popen(("/bin/sleep", "120"), start_new_session=True)
        _ = Path("child.pid").write_text(str(child.pid))
    record(
        transcript,
        {
            **planner_row(None),
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "sleep 8"}}],
        },
    )
    beginning_of_tool()
    if "--test-fault-held-prompt" in sys.argv:
        after_release(
            Path("release-fault"),
            lambda: frame({"id": request, "error": {"code": -32603, "message": "provider fault"}}),
        )
    if command == "reactive":
        record(transcript, planner_row("Parked until the tool completes"))
        reactive_reply()
    if command == "hold-no-stdin":
        threading.Event().wait()


def exit_peer() -> None:
    if "--test-child" in sys.argv:
        child = subprocess.Popen(("/bin/sleep", "120"), start_new_session=True)
        _ = Path("child.pid").write_text(str(child.pid))
    sys.exit(0)


def arm_background(transcript: Path, request: int) -> None:
    params = (
        {"DurationSeconds": 240, "Prompt": "timer prompt", "TimerCondition": "any"}
        if "--test-four-minute-timer" in sys.argv
        else {"DurationSeconds": 5, "Prompt": "timer prompt"}
    )
    update("tool_call", toolCallId="timer", name="schedule", status="in_progress", rawInput=params)
    if "--test-two-timers" in sys.argv:
        update(
            "tool_call",
            toolCallId="second-timer",
            name="schedule",
            status="in_progress",
            rawInput={"DurationSeconds": 600, "Prompt": "keep checking the long-running build"},
        )
    message("TIMER_SET")
    result(request)
    after_release(Path("release-tool"), lambda: trigger_background(transcript))


def complete_steer(transcript: Path, request: int) -> None:
    if "--test-early-command-result" in sys.argv:
        update("tool_call_update", toolCallId="tool-1", status="completed", rawOutput="WORK_DONE")
    gate = "release-steer" if "--test-overlap" in sys.argv else "release"
    finish = finish_timer_steer if "--test-timer-before-steer" in sys.argv else finish_steer
    after_release(Path(gate), lambda: finish(request, transcript))


TASK_NOTICE = {
    "type": "SYSTEM_MESSAGE",
    "content": f"[Message] timestamp={STAMP} sender={SID}/task-1 priority=0 content=done",
}


def provider_error(transcript: Path, request: int, command: str) -> None:
    """A model call that failed for good, as agy 1.6.3 reports it: an error step that only its own
    interface shows, the error as reply text, and a normal stop."""
    steps: list[dict[str, object]] = [{"type": "CORTEX_STEP_TYPE_USER_INPUT"}]
    if command != "provider-error-unrecorded":
        record(transcript, {"type": "SYSTEM_MESSAGE", "content": "context", "step_index": 0})
    if command == "provider-error-after-tool":
        call = {"name": "run_command", "args": {"CommandLine": "true"}}
        record(transcript, {**planner_row(None), "step_index": 1, "tool_calls": [call]})
        tool_result = {"type": "GENERIC", "source": "MODEL", "status": "DONE", "content": "done"}
        record(transcript, {**tool_result, "step_index": 2})
        steps.append({"type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE"})
        steps.append({"type": "CORTEX_STEP_TYPE_MCP_TOOL"})
    elif command == "provider-error-true-index":
        record(transcript, {"type": "GENERIC", "status": "DONE", "step_index": True})
    elif command == "provider-error-after-background-reply":
        record(transcript, {**TASK_NOTICE, "step_index": 1})
        record(transcript, {**planner_row("BACKGROUND DONE"), "step_index": 2})
        steps.append({"type": "CORTEX_STEP_TYPE_SYSTEM_MESSAGE"})
        steps.append({"type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE"})
    error = {
        "userErrorMessage": "Quota reached.",
        "shortError": "EXHAUSTED (code 429): Quota reached.",
    }
    steps.append({"type": "CORTEX_STEP_TYPE_ERROR_MESSAGE", "errorMessage": {"error": error}})
    if command == "provider-error-retried":
        steps.append({"type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE"})
    _ = Path("steps.json").write_text(json.dumps(steps))
    if command == "provider-error-truncated":
        _ = Path("steps-body").write_bytes(b'{"steps":[')
    message("\n\u26a0 Quota reached.\n")
    result(request, usage=False)


def background_error_after_reply(transcript: Path, request: int, command: str) -> None:
    """An answered prompt, and a background run that fails right after it. The reply reaches the
    transcript before the stop, or only once the steps were read; then the background run's notice
    can stand before it."""
    record(transcript, {"type": "SYSTEM_MESSAGE", "content": "context", "step_index": 0})

    reply = {**planner_row("OK"), "step_index": 1}
    rows = [reply, {**TASK_NOTICE, "step_index": 2}]
    if command == "background-error-notice-first":
        record(transcript, rows.pop())

    def write_rows() -> None:
        for row in rows:
            record(transcript, row)

    if command == "background-error":
        write_rows()
    else:
        after_release(Path("steps-read"), write_rows)
    kinds = ("USER_INPUT", "PLANNER_RESPONSE", "SYSTEM_MESSAGE")
    steps: list[dict[str, object]] = [{"type": f"CORTEX_STEP_TYPE_{kind}"} for kind in kinds]
    error = {"shortError": "EXHAUSTED (code 429): Quota reached."}
    steps.append({"type": "CORTEX_STEP_TYPE_ERROR_MESSAGE", "errorMessage": {"error": error}})
    _ = Path("steps.json").write_text(json.dumps(steps))
    message("OK")
    result(request)


def regular_prompt(transcript: Path, request: int, command: str) -> None:
    if command.startswith("fresh-"):
        fresh_prompt(transcript, request, command)
    elif command.startswith("background-error"):
        background_error_after_reply(transcript, request, command)
    elif command.startswith("provider-error"):
        provider_error(transcript, request, command)
    elif command == "transcript-error":
        record(transcript, {"type": "ERROR_MESSAGE", "error": "Individual quota reached."})
        result(request)
    else:
        plain_prompt(transcript, request, command)


def _prompt_blocks(data: Mapping[str, object]) -> list[dict[str, object]]:
    params = data["params"]
    assert is_object_dict(params)
    prompt = params["prompt"]
    assert is_object_list(prompt)
    blocks: list[dict[str, object]] = []
    for block in prompt:
        assert is_object_dict(block)
        blocks.append(block)
    return blocks


def prompt_text(data: Mapping[str, object]) -> str:
    return "".join(
        block["text"]
        for block in _prompt_blocks(data)
        if block["type"] == "text" and isinstance(block["text"], str)
    )


def prompt_media(data: Mapping[str, object]) -> list[dict[str, object]]:
    media: list[dict[str, object]] = []
    for block in _prompt_blocks(data):
        kind = block.get("type")
        if kind in ("image", "audio"):
            media.append({"mime_type": block.get("mimeType", ""), "uri": ""})
        elif kind == "resource" and is_object_dict(resource := block.get("resource")):
            media.append(
                {"mime_type": resource.get("mimeType", ""), "uri": resource.get("uri", "")}
            )
    return media


def _request_id(data: Mapping[str, object]) -> int:
    request = data["id"]
    assert type(request) is int
    return request


def handle_prompt(
    transcript: Path,
    data: Mapping[str, object],
    original: int | None,
) -> tuple[int | None, int | None]:
    request = _request_id(data)
    text = command = prompt_text(data)
    if "--test-force-reactive" in sys.argv:
        command = "reactive"
    written = command not in {"unwritten", "provider-error-unrecorded"}
    record_user_input(transcript, text, written=written, media=prompt_media(data))
    if command == "steer":
        assert original is not None
        result(original)
        complete_steer(transcript, request)
        return None, None
    # agy may omit live user_message_chunk. Emit an echo on selected paths to exercise both.
    if command in {"hold", "reactive", "background", "permission", "overlap-first"}:
        update("user_message_chunk", content={"type": "text", "text": text})
    if command in {"hold", "reactive", "hold-no-stdin"}:
        hold_prompt(transcript, command, request)
        return request, None
    permission_prompt = None
    if command == "background":
        arm_background(transcript, request)
    elif command == "overlap-first":
        Path("foreground-recorded").touch()
        after_release(Path("release-foreground"), lambda: foreground_first(transcript, request))
    elif command == "permission":
        permission_prompt = request
        update("tool_call", toolCallId="denied", name="run_command", status="pending")
        frame(
            {
                "id": "permission-1",
                "method": "session/request_permission",
                "params": {
                    "sessionId": SID,
                    "toolCall": {"title": "Run command"},
                    "options": [{"kind": "reject_once", "optionId": "deny"}],
                },
            }
        )
    elif command == "after-cancel":
        foreground_after_cancel(request)
    elif command == "eof":
        exit_peer()
    elif command == "noisy-usage":
        record(transcript, {"type": "SYSTEM_MESSAGE", "content": "[Message] sender=conv/task-1"})
        record(transcript, planner_row("unrelated background", tokens=2000))
        record(transcript, planner_row("incomplete foreground", tokens=1))
        message("OK")
        result(request)
    elif command in {"broken", "unwritten"}:
        frame({"id": request, "error": {"code": -32603, "message": "provider error"}})
    else:
        regular_prompt(transcript, request, command)
    return original, permission_prompt


def raw_peer(*, version: str, large_frames: bool) -> None:
    for _ in range(3 if large_frames else 1):
        request = object_of(json.loads, input())
        assert is_object_dict(request)
        frame(
            {
                "id": request["id"],
                "result": {
                    "protocolVersion": 1,
                    "sessionId": "conv-frames",
                    "agentInfo": {"version": version},
                },
            }
        )
    if large_frames:
        frame({"method": "test/blob", "params": ["x" * (10 * 1024**2)]})
        _ = sys.stdout.write('{"jsonrpc":"2.0","method":"test/tail","params":["end"]}')
        sys.stdout.flush()


def setup_session(method: str, request: int) -> None:
    if method == "session/load":
        if "--test-missing-session" in sys.argv:
            error = {"code": -32002, "message": f"Session not found: {SID}"}
            frame({"id": request, "error": error})
            return
        if "--test-stall-load" in sys.argv:
            threading.Event().wait()
        if "--test-gate-load" in sys.argv:
            gate = threading.Event()
            after_release(Path("release-load"), gate.set)
            Path("load-waiting").touch()
            gate.wait()
        message("REPLAYED_OLD_TEXT")
        update("usage_update", used=1, size=10)
    frame({"id": request, "result": {"sessionId": SID} if method == "session/new" else {}})
    if method == "session/load" and "--test-late-load-replay" in sys.argv:
        message("REPLAYED_OLD_TEXT")
        message("MEIVA_DISPLAY_TO_USER\nOld native reply")
        update("usage_update", used=2, size=10)
    if method == "session/load" and "--test-timer-replay-on-load" in sys.argv:
        replay_timer_on_load()


def replay_timer_on_load() -> None:
    update(
        "tool_call",
        toolCallId="old-timer-command",
        name="run_command",
        status="completed",
        rawInput={"CommandLine": "echo old timer"},
    )
    message("LATE_TIMER")
    update("usage_update", used=3, size=10)


def cancel_or_exit(transcript: Path, original: int | None) -> int | None:
    reactive_exit()
    if original is not None and "--test-ignore-cancel" not in sys.argv:
        cancel_prompt(transcript, original)
        return None
    return original


def set_model_reply(request: object, model: str) -> dict[str, object]:
    if "--test-unknown-model" in sys.argv:
        return {"id": request, "error": {"code": -32602, "message": f"Unknown model ID: {model}"}}
    if "--test-set-model-internal-error" in sys.argv:
        return {"id": request, "error": {"code": -32603, "message": "Internal error"}}
    return {"id": request, "result": {}}


def _handle_set_model(data: Mapping[str, object], request: object) -> None:
    params = data["params"]
    assert is_object_dict(params)
    model_id = params["modelId"]
    assert isinstance(model_id, str)
    frame(set_model_reply(request, model_id))


def _handle_permission_reply(data: Mapping[str, object], permission_prompt: int | None) -> None:
    assert permission_prompt is not None
    response = data["result"]
    assert is_object_dict(response)
    assert response["outcome"] == {"outcome": "selected", "optionId": "deny"}
    update("tool_call_update", toolCallId="denied", status="failed")
    result(permission_prompt)


def _dispatch_frame(
    data: Mapping[str, object],
    transcript: Path,
    original: int | None,
    permission_prompt: int | None,
) -> tuple[Path, int | None, int | None]:
    method = data.get("method")
    request = data.get("id")
    if method == "initialize":
        frame({"id": request, "result": initialize_result()})
    elif method in ("session/new", "session/load"):
        assert isinstance(method, str)
        setup_session(method, _request_id(data))
    elif method == "session/fork":
        forked = fork_session(data, _request_id(data))
        if forked is not None:
            transcript = forked
    elif method == "session/set_model":
        _handle_set_model(data, request)
    elif method == "session/cancel":
        original = cancel_or_exit(transcript, original)
    elif method == "session/prompt":
        original, permission_prompt = handle_prompt(transcript, data, original)
    elif request == "collision-receipt":
        Path("collision-receipt-read").touch()
    elif request in ("unresolved-stop", "foreground-stop"):
        Path(f"{request}-read").touch()
    elif request == "permission-1":
        _handle_permission_reply(data, permission_prompt)
    return transcript, original, permission_prompt


def main() -> None:
    home = Path(os.environ["HOME"])
    transcript = transcript_file(home, SID)
    transcript.parent.mkdir(parents=True, exist_ok=True)
    peer = ThreadingHTTPServer(("127.0.0.1", 0), LocalRPC)
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    original: int | None = None
    permission_prompt: int | None = None
    for line in sys.stdin:
        data = object_of(json.loads, line)
        assert is_object_dict(data)
        record(Path("frames.jsonl"), data)
        transcript, original, permission_prompt = _dispatch_frame(
            data, transcript, original, permission_prompt
        )


if __name__ == "__main__":
    if "--test-env" in sys.argv:
        _ = sys.stderr.write(json.dumps(dict(os.environ)) + "\n")
    elif "--test-no-acp" in sys.argv:
        sys.stderr.write("unknown command acp\n")
        sys.exit(2)
    elif "--test-legacy" in sys.argv:
        raw_peer(version="1.5.6", large_frames=False)
    elif "--test-large-frames" in sys.argv:
        raw_peer(version="1.6.2", large_frames=True)
    else:
        main()
