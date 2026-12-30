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
from base.lm.harness.antigravity.tests.fake_schedule import HeldScheduleState
from base.lm.harness.antigravity.tests.fake_turns import (
    cancel_prompt,
    foreground_after_cancel,
    foreground_first,
    fresh_prompt,
    hold_prompt,
    plain_prompt,
)
from base.lm.harness.antigravity.tests.fake_wire import (
    SID,
    STAMP,
    USAGE,
    after_release,
    background_notice,
    fork_session,
    frame,
    initialize_result,
    message,
    planner_row,
    reactive_exit,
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


def _trajectory_payload(target: str, held_schedule: HeldScheduleState | None) -> bytes:
    if held_schedule is not None and target == SID:
        return held_schedule.trajectory_bytes()
    fixture = Path("trajectory.json" if target == SID else f"trajectory-{target}.json")
    return (
        fixture.read_bytes()
        if fixture.exists()
        else b'{"status":"CASCADE_RUN_STATUS_IDLE","trajectory":{}}'
    )


def _summaries_payload(held_schedule: HeldScheduleState | None) -> bytes:
    fixture = Path("trajectories.json")
    if fixture.exists():
        return fixture.read_bytes()
    if held_schedule is not None:
        return held_schedule.summaries_bytes()
    return json.dumps(
        {"trajectorySummaries": {SID: {"status": "CASCADE_RUN_STATUS_IDLE"}}}
    ).encode()


def _make_rpc_handler(held_schedule: HeldScheduleState | None) -> type[BaseHTTPRequestHandler]:
    class LocalRPC(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            if self.headers.get("X-Codeium-Csrf-Token") != os.environ.get(
                "ANTIGRAVITY_SERVER_CSRF_TOKEN"
            ):
                self.send_error(403)
                return
            if self.path.endswith("/GetAllCascadeTrajectories"):
                payload = _summaries_payload(held_schedule)
            elif self.path.endswith("/GetCascadeTrajectory"):
                request = object_of(
                    json.loads, self.rfile.read(int(self.headers["Content-Length"]))
                )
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
                payload = _trajectory_payload(target, held_schedule)
            elif self.path.endswith("/GetCascadeTrajectorySteps"):
                request = object_of(
                    json.loads, self.rfile.read(int(self.headers["Content-Length"]))
                )
                offset = request.get("stepOffset") if is_object_dict(request) else None
                payload = (
                    held_schedule.steps_bytes(offset)
                    if held_schedule is not None and type(offset) is int
                    else steps_after(request)
                )
            else:
                payload = b"{}"
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                _ = self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            pass

    return LocalRPC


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
    Path("timer-returned").touch()
    after_release(
        Path("release"), lambda: finish_background(transcript, early_notice, early_planner)
    )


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


def _handle_held_prompt(
    held_schedule: HeldScheduleState, request: int, command: str
) -> tuple[int, None]:
    if command.startswith("held-arm"):
        held_schedule.arm(request, command)
    else:
        held_schedule.followup(request, command)
    return request, None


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


def cancel_or_exit(
    transcript: Path, original: int | None, held_schedule: HeldScheduleState | None = None
) -> int | None:
    reactive_exit()
    if held_schedule is not None:
        held_schedule.cancel()
        return None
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
    held_schedule: HeldScheduleState | None = None,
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
        original = cancel_or_exit(transcript, original, held_schedule)
    elif method == "session/prompt":
        if held_schedule is not None and prompt_text(data).startswith("held-"):
            original, permission_prompt = _handle_held_prompt(
                held_schedule, _request_id(data), prompt_text(data)
            )
        else:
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
    held_schedule = (
        HeldScheduleState(transcript) if "--test-hold-schedule-prompt" in sys.argv else None
    )
    peer = ThreadingHTTPServer(("127.0.0.1", 0), _make_rpc_handler(held_schedule))
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    original: int | None = None
    permission_prompt: int | None = None
    for line in sys.stdin:
        data = object_of(json.loads, line)
        assert is_object_dict(data)
        record(Path("frames.jsonl"), data)
        transcript, original, permission_prompt = _dispatch_frame(
            data, transcript, original, permission_prompt, held_schedule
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
