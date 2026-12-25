from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import Callable, Mapping
from functools import partial
from hashlib import sha256
from pathlib import Path

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

SID = "conv-acp"
STAMP = "2026-11-17T05:30:00Z"
USAGE = {"inputTokens": 10, "cachedReadTokens": 30, "outputTokens": 3, "thoughtTokens": 2}
STDOUT = threading.Lock()


def agy_version() -> str:
    for argument in sys.argv[1:]:
        if argument.startswith("--test-agy-version="):
            return argument.split("=", 1)[1]
    return "1.6.2"


def initialize_result() -> dict[str, object]:
    agent_capabilities: dict[str, object] = {}
    if "--test-fork-cap" in sys.argv:
        agent_capabilities["sessionCapabilities"] = {"fork": {}}
    if "--test-multimodal" in sys.argv:
        agent_capabilities["promptCapabilities"] = {
            "image": True,
            "audio": True,
            "embeddedContext": True,
        }
    for argument in sys.argv[1:]:
        if argument.startswith("--test-prompt-caps="):
            raw = argument.split("=", 1)[1]
            parsed = object_of(json.loads, raw)
            assert is_object_dict(parsed)
            agent_capabilities["promptCapabilities"] = parsed
    return {
        "protocolVersion": 1,
        "agentInfo": {"version": agy_version()},
        "agentCapabilities": agent_capabilities,
    }


def fork_session(data: Mapping[str, object], request: int) -> Path | None:
    raw_params: object = data.get("params")
    params = raw_params if is_object_dict(raw_params) else {}
    source = str(params.get("sessionId") or "")
    if "--test-fork-not-found" in sys.argv:
        frame(
            {
                "id": request,
                "error": {"code": -32002, "message": f"Session not found: {source}"},
            }
        )
        return None
    child = source if "--test-fork-same-id" in sys.argv else "conv-forked"
    if "--test-fork-empty-id" in sys.argv:
        child = ""
    home = Path(os.environ["HOME"])
    child_transcript = transcript_file(home, child)
    if child:
        child_transcript.parent.mkdir(parents=True, exist_ok=True)
        src_transcript = transcript_file(home, source)
        if src_transcript.is_file():
            _ = child_transcript.write_bytes(src_transcript.read_bytes())
        else:
            child_transcript.touch()
    frame({"id": request, "result": {"sessionId": child}})
    return child_transcript if child else None


def transcript_file(home: Path, session_id: str) -> Path:
    return (
        home
        / ".gemini/antigravity-cli/brain"
        / session_id
        / ".system_generated/logs/transcript_full.jsonl"
    )


def frame(payload: Mapping[str, object]) -> None:
    with STDOUT:
        _ = sys.stdout.write(json.dumps({"jsonrpc": "2.0", **payload}) + "\n")
        sys.stdout.flush()


def update(kind: str, **data: object) -> None:
    frame(
        {
            "method": "session/update",
            "params": {
                "sessionId": SID,
                "update": {"sessionUpdate": kind, **data},
            },
        }
    )


def message(text: str) -> None:
    update("agent_message_chunk", content={"type": "text", "text": text})


def result(request: int, reason: str = "end_turn", *, usage: bool = True) -> None:
    fields: dict[str, object] = {"stopReason": reason}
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


def record(path: Path, row: Mapping[str, object]) -> None:
    with path.open("a") as stream:
        _ = stream.write(json.dumps(row) + "\n")


def after_release(path: Path, action: Callable[[], object]) -> None:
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


def record_user_input(
    transcript: Path,
    text: str,
    *,
    written: bool,
    media: list[dict[str, object]] | None = None,
) -> None:
    if written:
        # Match agy CLI behavior: observed stripping U+0008 backspace when recording USER_INPUT.
        recorded = text.replace("\x08", "")
        row: dict[str, object] = {
            "type": "USER_INPUT",
            "status": "DONE",
            "content": f"<USER_REQUEST>\n{native_input_receipt(recorded)}\n</USER_REQUEST>",
        }
        if media:
            row["media"] = media
        record(transcript, row)
