from __future__ import annotations

import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import cast

from base.lm.harness.antigravity import antigravity_usage_command

SESSION = "00000000-0000-4000-8000-00000000f010"
STAMP = "2026-12-12T12:00:00Z"
WORK_INPUT = "fixture agy work step"


def _frame(values: dict[str, object]) -> None:
    _ = sys.stdout.write(json.dumps({"jsonrpc": "2.0", **values}) + "\n")
    _ = sys.stdout.flush()


def _updated(kind: str, **fields: object) -> None:
    _frame(
        {
            "method": "session/update",
            "params": {"sessionId": SESSION, "update": {"sessionUpdate": kind, **fields}},
        }
    )


def _wait_for_marker(marker: Path, *, seconds: float = 10) -> None:
    deadline = time.monotonic() + seconds
    while not marker.exists():
        if time.monotonic() > deadline:
            raise TimeoutError("fixture was not released")
        time.sleep(0.025)


def _append_rows(record: Path, *rows: dict[str, object]) -> None:
    with record.open("a", encoding="utf-8") as stream:
        for row in rows:
            _ = stream.write(json.dumps(row) + "\n")


def _live_work_prompt(record: Path, req: int, home: Path, prompt: str) -> None:
    args = {"path": "fixture-private-query"}
    tool_id = "fixture-provider-secret"
    input_row: dict[str, object] = {
        "step_index": 0,
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "status": "DONE",
        "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>",
    }
    planner: dict[str, object] = {
        "step_index": 1,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "DONE",
        "input_tokens": 10,
        "output_tokens": 4,
        "content": "MEIVA_HIDE_FROM_USER\nfixture-private-thinking",
        "tool_calls": [{"name": "read_file", "args": args}],
    }
    delayed = (home / "delay-agy-work-record").exists()
    if not delayed:
        _append_rows(record, input_row, planner)
    _updated("tool_call", toolCallId=tool_id, name="read_file", rawInput=args, status="in_progress")
    if delayed:
        (home / "agy-work-call-emitted").touch()
        _wait_for_marker(home / "release-agy-work-record")
        _append_rows(record, input_row)
        (home / "agy-work-input-recorded").touch()
        _wait_for_marker(home / "release-agy-work-planner")
        _append_rows(record, planner)
    _wait_for_marker(home / "release-agy-work-result")
    _append_rows(
        record,
        {
            "step_index": 2,
            "type": "GENERIC",
            "source": "MODEL",
            "status": "DONE",
            "content": "fixture-private-result",
        },
    )
    _updated(
        "tool_call_update",
        toolCallId=tool_id,
        status="completed",
        rawOutput="fixture-private-result",
    )
    next_step = 3
    if (home / "burst-agy-work").exists():
        next_step = _live_work_burst(record, next_step)
    if (home / "join-agy-work").exists():
        (home / "agy-work-joinable").touch()
        req, next_step = _joined_prompt(record, req, next_step)
    _wait_for_marker(home / "release-agy-work-turn")
    answer = "MEIVA_DISPLAY_TO_USER\nfixture AGY final reply"
    _append_rows(
        record,
        {
            "step_index": next_step,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "content": answer,
            "input_tokens": 10,
            "output_tokens": 3,
        },
    )
    _updated("agent_message_chunk", content={"type": "text", "text": answer})
    _frame({"id": req, "result": {"stopReason": "end_turn"}})


def _joined_prompt(record: Path, first: int, step: int) -> tuple[int, int]:
    """Take a prompt that joins the running turn, right after one more note of the first one."""
    joined = cast(dict[str, object], json.loads(sys.stdin.readline()))
    if joined.get("method") != "session/prompt":
        raise ValueError("expected a prompt that joins the running turn")
    params = cast(dict[str, list[dict[str, str]]], joined["params"])
    text = "".join(item["text"] for item in params["prompt"] if item.get("type") == "text")
    note = "MEIVA_HIDE_FROM_USER\nfixture note before the joined message"
    model = {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE"}
    _append_rows(
        record,
        {**model, "step_index": step, "content": note, "input_tokens": 10, "output_tokens": 4},
        {
            "step_index": step + 1,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
        },
    )
    _updated("agent_message_chunk", content={"type": "text", "text": note})
    _frame({"id": first, "result": {"stopReason": "end_turn"}})
    return cast(int, joined["id"]), step + 2


def _live_work_burst(record: Path, step: int) -> int:
    calls = [
        {"name": "list_dir", "args": {"path": "fixture-private-query"}},
        {"name": "read_file", "args": {"path": "fixture-private-query"}},
    ]
    result = {"type": "GENERIC", "source": "MODEL", "status": "DONE"}
    _append_rows(
        record,
        {
            "step_index": step,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "content": "",
            "input_tokens": 10,
            "output_tokens": 4,
            "tool_calls": calls,
        },
        {**result, "step_index": step + 1, "content": "fixture-private-result"},
        {**result, "step_index": step + 2, "content": "fixture-private-result"},
    )
    for i, call in enumerate(calls):
        tool_id = f"fixture-provider-secret-{i}"
        _updated("tool_call", toolCallId=tool_id, name=call["name"], rawInput=call["args"])
        _updated("tool_call_update", toolCallId=tool_id, status="completed")
    return step + 3


def _background(record: Path, release: Path) -> None:
    _wait_for_marker(release, seconds=8)
    text = "MEIVA_DISPLAY_TO_USER\ndetached fixture reply"  # the session's reply rule binds it
    rows: list[dict[str, object]] = [
        {
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "source": "SYSTEM",
            "content": f'[Message] timestamp={STAMP} sender={SESSION}/task-12 priority=0 content=Task id "12" finished',
        },
        {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "content": text,
            "input_tokens": 10,
            "cache_read_tokens": 0,
            "output_tokens": 3,
        },
    ]
    with record.open("a", encoding="utf-8") as stream:
        for row in rows:
            _ = stream.write(json.dumps(row) + "\n")


def _visibility_prefix(text: str, rows: list[str]) -> str:
    # Restore the fixture model's standing rule from the retained session transcript.
    ruled = "MEIVA_DISPLAY_TO_USER" in text or any(
        "Standing context from Meiva Multi-Harness Runtime (MMHR)" in row for row in rows
    )
    return "MEIVA_DISPLAY_TO_USER\n" if ruled else ""


def _prompt(record: Path, req: int, text: str, home: Path, images: int) -> None:
    rows = record.read_text(encoding="utf-8").splitlines() if record.exists() else []
    step = len(rows)
    answer = f"{_visibility_prefix(text, rows)}reply {step // 2 + 1}: {text}"
    intermediate = "intermediate planner step"
    blocks = home / "reply-blocks.json"
    if blocks.exists():
        intermediate, answer = cast(list[str], json.loads(blocks.read_text(encoding="utf-8")))
    rows_to_write: list[dict[str, object]] = [
        {
            "step_index": step,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "created_at": STAMP,
            "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
            "media": [{"type": "image"}] * images,
        },
        {
            "step_index": step + 1,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "created_at": STAMP,
            "model": "gemini-4-neon-high",
            "input_tokens": 10,
            "cache_read_tokens": 0,
            "output_tokens": 3,
            "content": answer,
        },
    ]
    multi_step = (home / "multi-step").exists()
    if multi_step:
        planner = rows_to_write[-1]
        call = {"name": "read_file", "args": {"path": "fixture.txt"}}
        result = {"type": "GENERIC", "source": "MODEL", "status": "DONE", "content": "fixture"}
        call_count = 129 if (home / "many-native-work-steps").exists() else 1
        rows_to_write[1:1] = [
            {**planner, "content": intermediate, "tool_calls": [call] * call_count},
            *({**result, "step_index": step + offset} for offset in range(2, 2 + call_count)),
        ]
        planner["step_index"] = step + 2 + call_count
    if (home / "unattributed").exists():
        _ = rows_to_write.pop()
    blank = (home / "blank").exists()
    if blank:
        rows_to_write[-1]["content"] = ""
        rows_to_write[-1]["output_tokens"] = 0
    with record.open("a", encoding="utf-8") as stream:
        for row in rows_to_write:
            _ = stream.write(json.dumps(row) + "\n")
    if multi_step:
        _updated(
            "tool_call",
            toolCallId="fixture-read",
            name="read_file",
            rawInput={"path": "fixture.txt"},
            status="pending",
        )
        _updated(
            "tool_call_update", toolCallId="fixture-read", status="completed", rawOutput="fixture"
        )
    if not blank:
        _updated("agent_message_chunk", content={"type": "text", "text": answer})
    steps = 2 if multi_step else 1
    output = 3 * (steps - int(blank))
    _updated("usage_update", used=10 * steps + output, size=1024)
    _frame(
        {
            "id": req,
            "result": {
                "stopReason": "refusal" if (home / "refuse").exists() else "end_turn",
                "usage": {
                    "inputTokens": 10 * steps,
                    "outputTokens": output,
                    "totalTokens": 10 * steps + output,
                },
            },
        }
    )


class _StepsRPC(BaseHTTPRequestHandler):
    """agy's own interface, the only place that holds the error a run ended with."""

    def do_POST(self) -> None:
        error = Path(os.environ["HOME"]) / "provider-error"
        steps: list[object] = []
        if self.path.endswith("/GetCascadeTrajectorySteps") and error.exists():
            detail = {"shortError": error.read_text(encoding="utf-8")}
            steps = [{"type": "CORTEX_STEP_TYPE_ERROR_MESSAGE", "errorMessage": {"error": detail}}]
        payload = json.dumps({"steps": steps}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        _ = self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


def _provider_error(record: Path, req: int, text: str, error: str) -> None:
    step = len(record.read_text(encoding="utf-8").splitlines()) if record.exists() else 0
    _append_rows(
        record,
        {
            "step_index": step,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "created_at": STAMP,
            "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
        },
    )
    _updated("agent_message_chunk", content={"type": "text", "text": f"\n\u26a0 {error}\n"})
    _frame({"id": req, "result": {"stopReason": "end_turn"}})


def _expect_permission_denial() -> None:
    _frame(
        {
            "id": "fixture-permission",
            "method": "session/request_permission",
            "params": {
                "sessionId": SESSION,
                "toolCall": {"title": "Fixture tool"},
                "options": [
                    {"kind": "allow_once", "optionId": "allow"},
                    {"kind": "reject_once", "optionId": "deny"},
                ],
            },
        }
    )
    response = cast(dict[str, object], json.loads(sys.stdin.readline()))
    if response.get("result") != {"outcome": {"outcome": "selected", "optionId": "deny"}}:
        raise ValueError("expected the client to reject the fixture tool")


def _check_images(images: list[dict[str, str]], home: Path) -> None:
    if images and (home / "no-images").exists():
        raise ValueError("the adapter sent an image despite an explicit unsupported capability")
    if images and images != [{"type": "image", "mimeType": "image/png", "data": "YQ=="}]:
        raise ValueError("unexpected inline fixture image")


def _handle_prompt(record: Path, req: int, params: dict[str, object], home: Path) -> bool:
    prompt = cast(list[dict[str, str]], params["prompt"])
    text = "".join(
        item["text"]
        for item in prompt
        if item.get("type") == "text" and isinstance(item.get("text"), str)
    )
    if text.splitlines()[-1:] == [WORK_INPUT]:
        _live_work_prompt(record, req, home, text)
        return True
    if (home / "reject-tool").exists():
        _expect_permission_denial()
    if (home / "exit-before-terminal").exists():
        return False
    refusal = home / "prompt-error"
    if refusal.exists():
        with (home / "prompts").open("a", encoding="utf-8") as log:
            _ = log.write("prompt\n")
        message = refusal.read_text(encoding="utf-8")
        _frame({"id": req, "error": {"code": -32603, "message": message}})
        return True
    provider_error = home / "provider-error"
    if provider_error.exists():
        _provider_error(record, req, text, provider_error.read_text(encoding="utf-8"))
        return True
    images = [item for item in prompt if item.get("type") == "image"]
    _check_images(images, home)
    _prompt(record, req, text, home, len(images))
    if (home / "background").exists():
        _background(record, home / "release-background")
    return True


def _usage() -> None:
    buckets = [
        {
            "window": "5h",
            "remaining_fraction": 1.0,
            "reset_time": "1970-01-01T00:00:00Z",
        },
        {
            "window": "weekly",
            "remaining_fraction": 1.0,
            "reset_time": "1970-01-01T00:00:00Z",
        },
    ]
    _ = sys.stdout.write(
        json.dumps(
            {
                "status": "SUCCESS",
                "num_turns": 0,
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {"name": "Gemini Models", "buckets": buckets},
                            {"name": "Claude and GPT models", "buckets": buckets},
                        ]
                    },
                },
            }
        )
        + "\n"
    )
    _ = sys.stdout.flush()


def _is_usage_invocation(argv: list[str]) -> bool:
    executable = Path(argv[0])
    if tuple(argv) == antigravity_usage_command(executable):
        return True
    return (
        len(argv) >= 4
        and argv[1] == "--log-file"
        and bool(argv[2])
        and tuple(argv) == antigravity_usage_command(executable, log_file=Path(argv[2]))
    )


def _set_model_reply(home: Path, req: object, model: object) -> dict[str, object]:
    unknown = home / "unknown-model"
    if unknown.exists() and model == unknown.read_text(encoding="utf-8"):
        return {"id": req, "error": {"code": -32602, "message": f"Unknown model ID: {model}"}}
    return {"id": req, "result": {}}


def main() -> None:
    home = Path(os.environ["HOME"])
    if _is_usage_invocation(sys.argv):
        _usage()
        return
    _ = (home / "workspace-export").write_text(
        os.environ.get("MEIVA_WORKSPACE", ""), encoding="utf-8"
    )
    expected = ["acp"]
    if (home / "skip-permissions").exists():
        expected.append("--dangerously-skip-permissions")
    if sys.argv[1:] != expected:
        raise ValueError("unexpected native Antigravity ACP arguments")
    record = (
        home
        / ".gemini/antigravity-cli/brain"
        / SESSION
        / ".system_generated/logs/transcript_full.jsonl"
    )
    record.parent.mkdir(parents=True, exist_ok=True)
    with (home / "launches").open("a", encoding="utf-8") as log:
        _ = log.write(f"{os.getpid()}\n")
    rpc = ThreadingHTTPServer(("127.0.0.1", 0), _StepsRPC)
    Thread(target=rpc.serve_forever, daemon=True).start()
    for line in sys.stdin:
        frame = cast(dict[str, object], json.loads(line))
        method, req = frame["method"], frame.get("id")
        parameters = cast(dict[str, object], frame.get("params"))
        if method == "initialize":
            _frame(
                {
                    "id": req,
                    "result": {
                        "protocolVersion": 1,
                        "agentInfo": {"version": "1.6.2"},
                        "agentCapabilities": {
                            "promptCapabilities": {"image": not (home / "no-images").exists()}
                        },
                    },
                }
            )
        elif method == "session/new":
            if record.exists():
                raise ValueError("expected a new conversation")
            _frame({"id": req, "result": {"sessionId": SESSION}})
        elif method == "session/load":
            if parameters.get("sessionId") != SESSION or not record.is_file():
                raise ValueError("expected the exact existing conversation")
            _frame({"id": req, "result": {}})
        elif method == "session/set_model":
            _frame(_set_model_reply(home, req, parameters.get("modelId")))
        elif method == "session/prompt" and not _handle_prompt(
            record, cast(int, req), parameters, home
        ):
            return


if __name__ == "__main__":
    main()
