from __future__ import annotations

import json
import os
import subprocess
import sys
import time

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of


def _emit(obj: dict[str, object]) -> None:
    _ = sys.stdout.write(json.dumps(obj) + "\n")
    _ = sys.stdout.flush()


def _handle_control(frame: dict[str, object], mode: str) -> None:
    req = frame.get("request")
    if not is_object_dict(req):
        return
    subtype = req.get("subtype")
    rid = frame.get("request_id")
    if subtype == "initialize":
        if mode == "init_error":
            _emit(
                {
                    "type": "control_response",
                    "response": {"subtype": "error", "request_id": rid, "error": "refused"},
                }
            )
            return
        _emit(
            {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": rid,
                    "response": {"account": {"email": "dev@example.com"}},
                },
            }
        )
        _emit(
            {
                "type": "system",
                "subtype": "init",
                "session_id": "s-1",
                "model": "claude-sonnet-5-5",
            }
        )
    elif subtype == "interrupt":
        _emit(
            {
                "type": "control_response",
                "response": {"subtype": "success", "request_id": rid, "response": {"ok": True}},
            }
        )
    elif subtype == "stop_task":
        _emit(
            {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": rid,
                    "response": {"stopped": req.get("task_id")},
                },
            }
        )


def _handle_user(frame: dict[str, object]) -> None:
    action = frame.get("action")
    if action == "trigger_inbound":
        _emit(
            {
                "type": "control_request",
                "request_id": "cli-99",
                "request": {"subtype": "can_use_tool"},
            }
        )
        reply = object_of(json.loads, sys.stdin.readline())
        _emit({"type": "echo_reply", "reply": reply})
    elif action == "emit_large":
        _emit(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "x" * 200_000}],
                },
            }
        )
    elif action == "emit_bad":
        _ = sys.stdout.write("{not-json\n")
        _ = sys.stdout.flush()
    elif action == "stop_reading":
        # Ask for an answer, go on talking, and never read another line.
        _emit(
            {
                "type": "control_request",
                "request_id": "cli-100",
                "request": {"subtype": "can_use_tool"},
            }
        )
        time.sleep(1)
        _emit({"type": "still_talking"})
        time.sleep(60)
    elif action == "spawn_child":
        child = subprocess.Popen(  # noqa: S603 — fixed self-invocation for teardown test
            [sys.executable, __file__, "--sleep"]
        )
        _emit({"type": "spawned", "pid": child.pid})


def main() -> None:
    if sys.argv[1:] == ["--sleep"]:
        time.sleep(60)
        return
    mode = os.environ.get("FAKE_MODE", "normal")
    if mode == "fail_fast":
        api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        _ = sys.stderr.write(f"startup failed token={api_key}\n")
        _ = sys.stderr.flush()
        raise SystemExit(2)
    for line in sys.stdin:
        frame = object_of(json.loads, line)
        if not is_object_dict(frame):
            continue
        frame_type = frame.get("type")
        if frame_type == "control_request":
            _handle_control(frame, mode)
        elif frame_type == "user":
            _handle_user(frame)


if __name__ == "__main__":
    main()
