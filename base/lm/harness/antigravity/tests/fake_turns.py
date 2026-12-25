"""Scripted prompt and turn scenarios for the fake stdio ACP peer."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

from base.lm.harness.antigravity.tests.fake_idle import (
    delegate_prompt,
    prepare_idle,
    replay_late_idle_echo,
)
from base.lm.harness.antigravity.tests.fake_replay import replay_prompt
from base.lm.harness.antigravity.tests.fake_wire import (
    SID,
    STAMP,
    after_release,
    background_notice,
    compact_command,
    declare_child,
    frame,
    message,
    planner_row,
    reactive_reply,
    record,
    result,
    update,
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
