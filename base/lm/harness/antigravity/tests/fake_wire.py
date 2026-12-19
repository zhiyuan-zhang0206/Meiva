from __future__ import annotations

import json
import os
import sys
import threading
import time
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Any

SID = "conv-acp"
STAMP = "2026-11-17T05:30:00Z"
USAGE = {"inputTokens": 10, "cachedReadTokens": 30, "outputTokens": 3, "thoughtTokens": 2}
STDOUT = threading.Lock()
_ACTIVE_SID = [SID]


def set_active_session(session_id: str) -> None:
    _ACTIVE_SID[0] = session_id


def agy_version() -> str:
    for argument in sys.argv[1:]:
        if argument.startswith("--test-agy-version="):
            return argument.split("=", 1)[1]
    return "1.5.14"


def _version_tuple(version: str) -> tuple[int, int, int]:
    parts = version.split("+", 1)[0].split(".")
    return (int(parts[0]), int(parts[1]), int(parts[2]))


def initialize_result() -> dict[str, Any]:
    version = agy_version()
    fork = _version_tuple(version) >= (1, 5, 23) and "--test-no-fork-capability" not in sys.argv
    capabilities: dict[str, object] = {"sessionCapabilities": {"fork": {}}} if fork else {}
    return {
        "protocolVersion": 1,
        "agentInfo": {"version": version},
        "agentCapabilities": capabilities,
    }


def transcript_file(home: Path, session_id: str) -> Path:
    return (
        home
        / ".gemini/antigravity-cli/brain"
        / session_id
        / ".system_generated/logs/transcript_full.jsonl"
    )


def fork_session(data: dict[str, Any], request: int) -> Path:
    home = Path(os.environ["HOME"])
    params = data["params"]
    source = params["sessionId"]
    source_transcript = transcript_file(home, source)
    if "--test-fork-error" in sys.argv:
        frame({"id": request, "error": {"code": -32000, "message": "fork failed"}})
        return source_transcript
    child = "conv-fork"
    child_transcript = transcript_file(home, child)
    if "--test-fork-no-transcript" not in sys.argv:
        child_transcript.parent.mkdir(parents=True, exist_ok=True)
        child_transcript.write_bytes(
            source_transcript.read_bytes() if source_transcript.exists() else b""
        )
    set_active_session(child)
    frame({"id": request, "result": {"sessionId": child}})
    return child_transcript


def frame(payload: dict[str, Any]) -> None:
    with STDOUT:
        _ = sys.stdout.write(json.dumps({"jsonrpc": "2.0", **payload}) + "\n")
        sys.stdout.flush()


def update(kind: str, **data: Any) -> None:
    frame(
        {
            "method": "session/update",
            "params": {
                "sessionId": _ACTIVE_SID[0],
                "update": {"sessionUpdate": kind, **data},
            },
        }
    )


def message(text: str) -> None:
    update("agent_message_chunk", content={"type": "text", "text": text})


def result(request: int, reason: str = "end_turn", *, usage: bool = True) -> None:
    fields: dict[str, Any] = {"stopReason": reason}
    if usage:
        fields["usage"] = USAGE
    frame({"id": request, "result": fields})


def compact_command(transcript: Path, request: int) -> None:
    if "--test-compact-exit" in sys.argv:
        os._exit(17)
    if "--test-compact-error" in sys.argv:
        frame({"id": request, "error": {"code": -32603, "message": "compaction failed"}})
        return
    if "--test-compact-no-checkpoint" in sys.argv:
        result(request)
        return
    for argument in sys.argv[1:]:
        if argument.startswith("--test-compact-stop-reason="):
            result(request, reason=argument.split("=", 1)[1])
            return
    if "--test-compact-checkpoint-late" in sys.argv:
        result(request)
        Path("compact-result-sent").touch()
        after_release(
            Path("release-compact-checkpoint"),
            lambda: (
                record(
                    transcript, {"type": "CHECKPOINT", "status": "DONE", "content": "compacted"}
                ),
                update("usage_update", used=10, size=100),
            ),
        )
        return
    record(transcript, {"type": "CHECKPOINT", "status": "DONE", "content": "compacted"})
    update("usage_update", used=10, size=100)
    result(request)


def record(path: Path, row: dict[str, Any]) -> None:
    with path.open("a") as stream:
        _ = stream.write(json.dumps(row) + "\n")


def after_release(path: Path, action: Any) -> None:
    def wait() -> None:
        while not path.exists():
            time.sleep(0.005)
        action()

    threading.Thread(target=wait, daemon=True).start()


def planner_row(text: str | None, *, tokens: int = 10) -> dict[str, object]:
    return {
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "input_tokens": tokens,
        "cache_read_tokens": 30,
        "output_tokens": 3,
        "content": text,
    }


def declare_child(transcript: Path, *, sender: str = "child-conv") -> str:
    descriptors = transcript.parent.parent / "subagents"
    descriptors.mkdir(exist_ok=True)
    _ = (descriptors / f"{sender}.json").write_text(json.dumps({"conversationId": sender}))
    return sender


def background_notice(transcript: Path) -> None:
    sender = declare_child(transcript) if "--test-native-child" in sys.argv else SID + "/task-1"
    record(
        transcript,
        {
            "type": "SYSTEM_MESSAGE",
            "content": f"[Message] timestamp={STAMP} sender={sender} priority=MESSAGE_PRIORITY_HIGH content=timer prompt",
        },
    )


def exit_reactive_prompt(mode: str) -> None:
    if mode == "clean":
        frame({"method": "test/unknown_notification"})
    elif mode == "usage":
        update("usage_update", used=51, size=1000)
    elif mode == "schedule":
        update(
            "tool_call",
            toolCallId="timer",
            name="schedule",
            status="pending",
            rawInput={"DurationSeconds": 7200},
        )
    elif mode == "protocol":
        _ = sys.stdout.write("{broken ACP JSON\n")
        sys.stdout.flush()
    elif mode == "invalid_envelope":
        frame({})
    elif mode == "delayed_eof":
        os.close(sys.stdout.fileno())
        while not Path("allow-natural-exit").exists():
            time.sleep(0.005)
    elif mode == "unknown":
        os.close(sys.stdout.fileno())
        return
    os._exit(17 if mode == "nonzero" else 0)


def reactive_reply() -> None:
    message("Parked until the tool completes")
    if "--test-reactive-tool-boundary" in sys.argv:
        tool_started = partial(
            update, "tool_call", toolCallId="reactive-work", name="run_command", status="pending"
        )
        if "--test-hold-reactive-tool" in sys.argv:
            after_release(Path("release-reactive-tool"), tool_started)
        else:
            tool_started()
    else:
        update("usage_update", used=50, size=1000)
    _release_reactive_exit()


def _release_reactive_exit() -> None:
    for flag in sys.argv:
        if flag.startswith("--test-reactive-exit="):
            mode = flag.split("=", 1)[1]
            after_release(Path("release-exit"), partial(exit_reactive_prompt, mode))
            return


def reactive_exit() -> None:
    if "--test-reactive-exit=interrupt" in sys.argv:
        exit_reactive_prompt("interrupt")


def native_input_receipt(text: str) -> str:
    for argument in sys.argv[1:]:
        if argument.startswith("--test-receipt="):
            content, _, key = argument.removeprefix("--test-receipt=").partition(":")
            if key and content == text:
                digest = sha256(key.encode()).hexdigest()
                return f"<!-- meiva-input:{digest} -->\n{text}"
    return text


def record_user_input(transcript: Path, text: str, *, written: bool) -> None:
    if written:
        record(
            transcript,
            {
                "type": "USER_INPUT",
                "content": f"<USER_REQUEST>\n{native_input_receipt(text)}\n</USER_REQUEST>",
            },
        )
