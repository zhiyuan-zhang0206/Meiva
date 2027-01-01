from __future__ import annotations

import base64
import json
import os
import queue
import re
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep
from typing import TypeGuard, cast

from mmhr.agent_host.invocation.provider.tests.claude_input import (
    fixture_inbox,
    previous_turns,
    sdk_ask,
    sdk_restart,
    sdk_roundtrip,
)


def _object(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


def _decode(line: str) -> dict[str, object]:
    value = cast(object, json.loads(line))
    if not _object(value):
        raise TypeError("expected JSON object")
    return value


_STDOUT = threading.Lock()
# meiva:note
# turn to end (and then runs as the next turn), unless the turn absorbs it: `_ABSORBER` is the queue
# of a turn of its own that takes the next input, the way the CLI joins one at a tool boundary.
_TURN = threading.RLock()
_ABSORBER: list[queue.Queue[dict[str, object]]] = []


def _emit(value: dict[str, object]) -> None:
    with _STDOUT:
        _ = sys.stdout.write(json.dumps(value) + "\n")
        _ = sys.stdout.flush()


def _session() -> tuple[str, bool]:
    for arg in sys.argv[1:]:
        if arg.startswith(("--session-id=", "--resume=")):
            return arg.split("=", 1)[1], arg.startswith("--resume=")
    raise RuntimeError("expected explicit fresh or resumed session")


def _append(record: Path, value: dict[str, object]) -> None:
    with record.open("a", encoding="utf-8") as stream:
        _ = stream.write(json.dumps(value) + "\n")


def _log(record: Path, common: dict[str, object], **row: object) -> None:
    _append(record, dict(common, **row))


def _assistant(
    ident: str, content: Sequence[Mapping[str, object]], stop_reason: str | None = None
) -> dict[str, object]:
    message: dict[str, object] = {
        "role": "assistant",
        "id": ident,
        "model": "claude-sonnet-5-5",
        "content": content,
        "usage": {
            "input_tokens": 100,
            "cache_read_input_tokens": 25,
            "cache_creation_input_tokens": 5,
            "output_tokens": 7,
        },
    }
    if stop_reason is not None:
        message["stop_reason"] = stop_reason
    return message


def _result(session: str, **fields: object) -> dict[str, object]:
    return {
        "type": "result",
        "subtype": "success",
        "duration_ms": 1,
        "duration_api_ms": 1,
        "is_error": False,
        "num_turns": 1,
        "session_id": session,
        "usage": {},
        "modelUsage": {"claude-sonnet-5-5": {"contextWindow": 1_000_000}},
        **fields,
    }


def _stream_fixture(record: Path, session: str, key: str) -> str:
    def stream(event: dict[str, object], *, child: bool = False) -> None:
        parent = "fixture-child" if child else None
        _emit(
            {
                "type": "stream_event",
                "session_id": session,
                "uuid": key,
                "parent_tool_use_id": parent,
                "event": event,
            }
        )

    def start(index: int, *, child: bool = False) -> None:
        block = {"type": "text"}
        stream({"type": "content_block_start", "index": index, "content_block": block}, child=child)

    def text(index: int, chunk: str, *, child: bool = False) -> None:
        delta = {"type": "text_delta", "text": chunk}
        stream({"type": "content_block_delta", "index": index, "delta": delta}, child=child)

    stream({"type": "message_start", "message": {"id": f"msg-{key}"}})
    start(0, child=True)
    text(0, "MEIVA_DISPLAY_TO_USER\nprivate child", child=True)
    start(1)
    text(1, "MEIVA_HIDE_FROM_USER\nprivate plan")
    stream({"type": "content_block_stop", "index": 1})
    start(2)
    text(2, "MEIVA_DIS")
    text(2, "PLAY_TO_USER\nfirst ")
    text(2, "second")
    if not _wait_for(record.parent / "release-stream-fixture", 20):
        raise TimeoutError("live Chat test did not release the provider")
    stream({"type": "content_block_stop", "index": 2})
    return "MEIVA_DISPLAY_TO_USER\nfirst second"


def _work_fixture(record: Path, common: dict[str, object], key: str, prompt: str) -> str:
    live = prompt != "fixture legacy work"
    identifiers = [
        f"fixture-provider-secret-{i}" for i in range(129 if prompt == "fixture long work" else 1)
    ]
    use, result = f"tool-use-{key}", f"tool-result-{key}"
    query = {"query": "fixture-private-query"}
    call = _assistant(
        f"message-{use}",
        [{"type": "tool_use", "id": i, "name": "WebSearch", "input": query} for i in identifiers],
        "tool_use",
    )
    _log(record, common, type="assistant", uuid=use, parentUuid=key, message=call)
    if live:
        _emit({"type": "assistant", "message": call, "session_id": common["sessionId"]})
        if not _wait_for(record.parent / "release-work-fixture", 20):
            raise TimeoutError("live work test did not release the provider")
    answers = [
        {
            "type": "tool_result",
            "tool_use_id": i,
            "is_error": False,
            "content": "fixture-private-result",
        }
        for i in identifiers
    ]
    message = {"role": "user", "content": answers}
    _log(record, common, type="user", uuid=result, parentUuid=use, message=message)
    if live:
        _emit({"type": "user", "message": message, "session_id": common["sessionId"]})
    return result


def _reply_to_attachment(prompt: str) -> str | None:
    marker = "Files attached to the user's message (relative to this workspace):\n"
    _, mark, note = prompt.partition(marker)
    if not mark or not note.endswith("Read the uploaded file."):
        return None
    assert "[Report](./report.md)" in prompt and "![Plot](./plot.png)" in prompt
    attachment = Path(note.splitlines()[0].removeprefix("- "))
    if attachment.read_bytes() != b"an attached file\x00" * 3000:
        raise ValueError("Attachment differs from the synthetic input")
    _ = Path("sent-report.md").write_text("# Agent created this Markdown")
    _ = Path("sent-image.png").write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGMwaDgAAAJUAXHIMWMAAAAAAElFTkSuQmCC"
        )
    )
    return "[Agent generated file](./sent-report.md)\n\n![Agent generated image](./sent-image.png)"


def _environment_reply() -> str:
    keys = (
        "HOME",
        "HTTPS_PROXY",
        "MEIVA_NODE_HOME",
        "CLAUDE_CODE_SDK_READS_SESSION_STATE",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "OPENAI_API_KEY",
        "MEIVA_CLUSTER_SECRET",
        "PYTEST_CURRENT_TEST",
    )
    return json.dumps({key: os.environ.get(key) for key in keys})


def _sdk_home_reply() -> str:
    # The host home a `meiva` process started from the CLI's shell resolves: the same interpreter
    # wrapper and environment the SDK runs with.
    program = (
        "import os; from base.paths.home import user_home; "
        "from base.paths.host_home import host_home; "
        "print(host_home(os.environ, user_home=user_home()))"
    )
    resolved = subprocess.run(  # noqa: S603 - trusted fixture interpreter and fixed program
        [os.environ["MEIVA_PYTHON"], "-c", program], capture_output=True, text=True, check=True
    )
    return resolved.stdout.strip()


def _flag(name: str) -> str:
    return sys.argv[sys.argv.index(name) + 1]


def _permission_reply() -> str:
    mode = _flag("--permission-mode")
    managed = os.environ.get("CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST") == "1"
    scrubbed = os.environ.get("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB") == "1"
    allowed = _flag("--allowedTools").split(",") if "--allowedTools" in sys.argv else []
    mcp = _flag("--mcp-config") if "--mcp-config" in sys.argv else ""
    instruction = " ".join(sys.argv)
    return json.dumps(
        {
            "mode": "default" if scrubbed else mode,
            "host_mcp": "meiva_host" in mcp,
            "settings": json.loads(_flag("--settings")) if "--settings" in sys.argv else {},
            "code_mode": "Meiva Python SDK (Code Mode)" in instruction,
            "send_advertised": "meiva.agents.send_message(" in instruction,
            "workspace": os.environ.get("MEIVA_WORKSPACE"),
            "sdk_env": [
                os.environ.get(key)
                for key in ("MEIVA_PYTHON", "MEIVA_PYTHON_EXECUTABLE", "MEIVA_HOST_SDK_SOCKET")
            ],
            "allowed": sorted(allowed),
            "managed": managed,
            "scrubbed": scrubbed,
        }
    )


def _reply_with_file_link(prompt: str) -> str | None:
    if prompt not in {"publish a file link", "keep a file link private"}:
        return None
    marker = "MEIVA_DISPLAY_TO_USER" if prompt == "publish a file link" else "MEIVA_HIDE_FROM_USER"
    report = Path(os.environ["MEIVA_HOME"]) / "artifacts" / "live report.md"
    return f"{marker}\n[Live report]({report.as_uri()}#heading)"


def _input_blocks(content: object) -> tuple[str, tuple[object, ...]]:
    if isinstance(content, str):
        return content, ()
    if not isinstance(content, list):
        raise TypeError("expected text or ordered blocks")
    texts: list[str] = []
    images: list[object] = []
    for block in cast(list[object], content):
        if not _object(block):
            raise TypeError("expected an input block")
        if block.get("type") == "text" and isinstance(text := block.get("text"), str):
            texts.append(text)
        elif block.get("type") == "image":
            images.append(block.get("source"))
        else:
            raise TypeError("unexpected input block")
    return "\n\n".join(texts), tuple(images)


def _assert_inline_image(prompt: str, images: tuple[object, ...]) -> None:
    if not prompt.endswith("Look at the screenshot."):
        return
    (image,) = images
    if not _object(image) or image.get("media_type") != "image/png":
        raise ValueError("The screenshot must arrive as a PNG input block")
    data = image.get("data")
    target = Path(next(line[2:] for line in prompt.splitlines() if line.endswith("/shot.png")))
    if not isinstance(data, str) or base64.b64decode(data, validate=True) != target.read_bytes():
        raise ValueError("Inline PNG and workspace PNG must match")


def _rate_limit(session: str, uuid: str, **info: object) -> None:
    _emit(
        {
            "type": "rate_limit_event",
            "uuid": uuid,
            "session_id": session,
            "rate_limit_info": {"status": "allowed", **info},
        }
    )


def _emit_rate_limits(prompt: str, session: str) -> None:
    if prompt == "fixture unified quotas":
        window = {"status": "allowed", "utilization": 0.15, "resetsAt": 1797800000}
        weekly = {"status": "rejected", "utilization": 1.0, "resetsAt": 1797861600}
        _rate_limit(
            session,
            "fixture-unified",
            resetsAt=1797861600,
            rateLimitType="seven_day",
            unifiedWindows={"five_hour": window, "seven_day": weekly},
        )
    elif prompt == "fixture quotas":
        _rate_limit("different-session", "fixture-weekly", rateLimitType="weekly", utilization=1)
        _rate_limit(session, "fixture-seven_day", rateLimitType="seven_day", utilization=0.25)


def _prompt(inbound: dict[str, object], record: Path, session: str) -> None:
    parent, count = previous_turns(record)
    content = inbound["message"]
    if not _object(content):
        raise TypeError("expected the input message")
    sent, images = _input_blocks(content.get("content"))
    _assert_inline_image(sent, images)
    prompt, ruled = fixture_inbox(sent, record)
    common: dict[str, object] = {
        "sessionId": session,
        "timestamp": datetime.now(UTC).isoformat(),
        "isSidechain": False,
    }
    key = inbound["uuid"]
    if not isinstance(key, str):
        raise TypeError("expected an input UUID")
    if prompt == "fixture unreadable record":
        with record.open("a", encoding="utf-8") as stream:
            _ = stream.write("{not json\n")
    else:
        _append(
            record,
            dict(common, type="user", uuid=key, parentUuid=parent, message=inbound["message"]),
        )
    _emit(dict(inbound, session_id=session))
    answer = _reply_to_attachment(sent) or f"reply {count + 1}: {prompt}"
    if prompt == "disconnect":
        raise SystemExit(3)
    if prompt in {"wait", *_INTERRUPTIBLE}:
        _WAITING[:] = [(prompt, session)] if prompt in _INTERRUPTIBLE else []
        return
    answer = _fixture_answer(prompt, answer, record, common, session, key)
    if ruled and not answer.startswith("MEIVA_") and prompt != "render unmarked fixture":
        answer = f"MEIVA_DISPLAY_TO_USER\n{answer}"
    stop_parent = (
        _work_fixture(record, common, key, prompt)
        if prompt in {"fixture work step", "fixture legacy work", "fixture long work"}
        else key
    )
    stop_parent, deferred = _fixture_steering(prompt, record, common, session, stop_parent)
    message = _assistant(f"msg-{key}", [{"type": "text", "text": answer}], "end_turn")
    if prompt not in {"omit transcript stop", "fixture unreadable record"}:
        _log(
            record,
            common,
            type="assistant",
            uuid="stop-" + key,
            parentUuid=stop_parent,
            message=message,
            apiBlockIndex=_ANSWER_BLOCK.get(prompt, 0),
        )
    _emit({"type": "assistant", "message": message, "session_id": session})
    _emit(_result(session, result=answer, stop_reason="end_turn"))
    if deferred is not None:
        _prompt(deferred, record, session)


def _fixture_answer(
    prompt: str, answer: str, record: Path, common: dict[str, object], session: str, key: str
) -> str:
    answer = {
        "render public fixture": "MEIVA_DISPLAY_TO_USER\npublic fixture reply",
        "render private fixture": "MEIVA_HIDE_FROM_USER\nprivate fixture reply",
        "render unmarked fixture": "unmarked fixture reply",
        "visibility correction": "MEIVA_HIDE_FROM_USER\nVisibility corrected.",
    }.get(prompt, answer)
    answer = _reply_with_file_link(prompt) or answer
    if prompt.startswith("sdk send to "):
        answer = sdk_roundtrip(prompt.removeprefix("sdk send to "))
    if prompt == "fixture self restart":
        answer = sdk_restart()
    elif prompt.startswith("fixture self restart claude_code "):
        model, effort = prompt.removeprefix("fixture self restart claude_code ").split()
        answer = sdk_restart("claude_code", model, effort)
    if prompt in {"fixture ask user", "fixture stream reply"}:
        answer = (
            sdk_ask() if prompt == "fixture ask user" else _stream_fixture(record, session, key)
        )
    _emit_rate_limits(prompt, session)
    if prompt == "fixture cd subdirectory":
        # A kept Bash shell carries a `cd`, so a later init reports a directory under the workspace.
        _emit(
            {
                "type": "system",
                "subtype": "init",
                "session_id": session,
                "cwd": str(Path.cwd() / "sub"),
            }
        )
    if prompt in _BACKGROUND_FIXTURES:
        _start_background_task(record, common, session, prompt)
    if prompt == "fixture schedule wakeup":
        _schedule_wakeup(record, common, session)
    if prompt == "check provider environment":
        answer = _environment_reply()
    if prompt == "read fixture permission mode":
        answer = _permission_reply()
    if prompt == "resolve the sdk home":
        answer = _sdk_home_reply()
    return answer


# prompt -> (task id, task type, description, release file, the CLI's own answer)
_BACKGROUND_FIXTURES = {
    "fixture background task": (
        "task-fixture",
        "local_agent",
        "fixture sub-agent",
        "release-background-fixture",
        "background fixture done",
    ),
    "fixture held background task": (
        "held-fixture",
        "local_agent",
        "fixture held sub-agent",
        "release-held-fixture",
        "held background done",
    ),
    "fixture absorbing background task": (
        "absorb-fixture",
        "local_agent",
        "fixture absorbing sub-agent",
        "release-absorb-fixture",
        "absorbing background done",
    ),
    "fixture compacting background task": (
        "compact-fixture",
        "local_agent",
        "fixture compacting sub-agent",
        "release-compact-fixture",
        "compacting background done",
    ),
    "fixture messaging sub-agent": (
        "message-fixture",
        "local_agent",
        "fixture messaging sub-agent",
        "release-message-fixture",
        "sub-agent message answered",
    ),
    "fixture background bash": (
        "bash-fixture",
        "local_bash",
        "fixture background command",
        "release-bash-fixture",
        "background bash done",
    ),
}


def _wait_for(release: Path, seconds: float = 30) -> bool:
    deadline = monotonic() + seconds
    while not release.is_file():
        if monotonic() >= deadline:
            return False
        sleep(0.01)
    return True


def _own_turn(
    record: Path,
    common: dict[str, object],
    session: str,
    name: str,
    answer: str,
    origin: dict[str, object] | None,
    hold: Path | None = None,
    *,
    wake_prompt: str | None = None,
    absorb: queue.Queue[dict[str, object]] | None = None,
) -> None:
    """A turn the CLI runs by itself: content and a result with no echoed user message.

    Like Claude Code 2.1.322, the record opens it with a `user` row never sent on stdout: one that
    carries the CLI's own `origin` (a `<task-notification>` for a finished background task), or,
    for a fired timer, an `isMeta` row with `turnOrigin` `scheduled` holding the timer's prompt.
    Like 2.1.354, a message of a running sub-agent is an `isMeta` row with the `peer` origin.
    With `absorb` the turn takes the next stdin input: a `queued_command` attachment row naming its
    uuid, and the input's echo on stdout, before the answer.
    """
    with _TURN:
        _own_turn_rows(record, common, session, name, answer, origin, hold, wake_prompt, absorb)


def _own_turn_rows(
    record: Path,
    common: dict[str, object],
    session: str,
    name: str,
    answer: str,
    origin: dict[str, object] | None,
    hold: Path | None,
    wake_prompt: str | None,
    absorb: queue.Queue[dict[str, object]] | None,
) -> None:
    _emit({"type": "system", "subtype": "init", "session_id": session, "cwd": str(Path.cwd())})
    parent, _ = previous_turns(record)
    if origin is not None or wake_prompt is not None:
        if origin is not None and origin["kind"] == "peer":
            kind: dict[str, object] = {"origin": origin, "isMeta": True, "turnOrigin": "peer"}
            content = f"Another Claude session sent a message:\n{origin['body']}"
        elif origin is not None:
            kind = {"origin": origin}
            content = f"<task-notification>{name}</task-notification>"
        else:
            kind = {"isMeta": True, "turnOrigin": "scheduled", "wakeupSource": "loop_wakeup"}
            content = wake_prompt or ""
        opening = f"opening-{name}"
        _log(
            record,
            common,
            **kind,
            type="user",
            uuid=opening,
            parentUuid=parent,
            promptId=f"prompt-{name}",
            message={"role": "user", "content": content},
            timestamp=datetime.now(UTC).isoformat(),
        )
        parent = opening
    if name == "answer-compact-fixture":
        _emit({"type": "system", "subtype": "compact_boundary", "session_id": session})
    if absorb is not None:
        parent = _tool_boundary(record, common, session, name, parent)
        parent = _absorb_queued(record, common, session, parent, absorb.get(timeout=30))
    answer = f"MEIVA_DISPLAY_TO_USER\n{answer}"  # the session's reply rules bind its own turns
    message = _assistant(f"msg-{name}", [{"type": "text", "text": answer}], "end_turn")
    stamp = datetime.now(UTC).isoformat()
    _log(
        record,
        common,
        type="assistant",
        uuid=name,
        parentUuid=parent,
        message=message,
        timestamp=stamp,
    )
    _emit({"type": "assistant", "message": message, "session_id": session})
    if hold is not None:
        _ = _wait_for(hold)
    done = _result(session, result=answer, stop_reason="end_turn")
    _emit(done if origin is None else dict(done, origin=origin))


def _tool_boundary(
    record: Path, common: dict[str, object], session: str, name: str, parent: object
) -> str:
    """A tool call and its result inside the turn: the boundary where the CLI joins a queued input."""
    call = {"type": "tool_use", "id": f"toolu-{name}", "name": "Read", "input": {"path": "x"}}
    message = _assistant(f"msg-call-{name}", [call], "tool_use")
    now = datetime.now(UTC).isoformat()
    call_id = f"call-{name}"
    _log(
        record,
        common,
        type="assistant",
        uuid=call_id,
        parentUuid=parent,
        message=message,
        timestamp=now,
    )
    _emit({"type": "assistant", "message": message, "session_id": session})
    returned = {"type": "tool_result", "tool_use_id": f"toolu-{name}", "content": "read"}
    result = {"role": "user", "content": [returned]}
    _log(
        record,
        common,
        type="user",
        uuid=f"result-{name}",
        parentUuid=call_id,
        message=result,
        timestamp=now,
    )
    _emit({"type": "user", "message": result, "session_id": session, "uuid": f"result-{name}"})
    return f"result-{name}"


def _start_background_task(
    record: Path, common: dict[str, object], session: str, prompt: str
) -> None:
    task_id, task_type, description, release, answer = _BACKGROUND_FIXTURES[prompt]

    def note(subtype: str, **fields: object) -> None:
        _emit(
            {
                "type": "system",
                "subtype": subtype,
                "task_id": task_id,
                "session_id": session,
                **fields,
            }
        )

    note(
        "task_started", description=description, uuid=f"task-started-{task_id}", task_type=task_type
    )

    def finish() -> None:
        if not _wait_for(record.parent / release):
            return
        absorb: queue.Queue[dict[str, object]] | None = None
        if task_id in {"absorb-fixture", "compact-fixture", "message-fixture"}:
            absorb = queue.Queue()
            _ABSORBER.append(absorb)
        if task_id == "message-fixture":
            sender = {"from": task_id, "senderTaskId": task_id, "name": "fork", "body": "Halfway"}
            peer: dict[str, object] = {"kind": "peer", **sender}
            _own_turn(record, common, session, f"answer-{task_id}", answer, peer, absorb=absorb)
            return
        note("task_updated", patch={"status": "completed"})
        note(
            "task_notification",
            status="completed",
            output_file=f"/tasks/{task_id}.output",
            summary=f"{description} finished",
            uuid=f"task-notification-{task_id}",
        )
        origin: dict[str, object] = {"kind": "task-notification", "producer": "session-task"}
        held = task_id in {"held-fixture", "compact-fixture"}
        hold = record.parent / "release-answer-fixture" if held else None
        _own_turn(record, common, session, f"answer-{task_id}", answer, origin, hold, absorb=absorb)

    threading.Thread(target=finish, daemon=True).start()


def _schedule_wakeup(record: Path, common: dict[str, object], session: str) -> None:
    call: dict[str, object] = {
        "type": "tool_use",
        "id": "toolu_wakeup_fixture",
        "name": "ScheduleWakeup",
        "input": {"delaySeconds": 60, "prompt": "WAKE fired", "reason": "fixture", "noop": False},
    }
    message = _assistant("msg-wakeup-call", [call])
    _emit({"type": "assistant", "message": message, "session_id": session})
    returned = {
        "type": "tool_result",
        "tool_use_id": "toolu_wakeup_fixture",
        "content": "Next wakeup scheduled (in 60s).",
    }
    _emit(
        {
            "type": "user",
            "message": {"role": "user", "content": [returned]},
            # No `scheduledFor`: the host dates the timer from the delay in the content.
            "tool_use_result": {"clampedDelaySeconds": 60, "wasClamped": False},
            "session_id": session,
            "uuid": "wakeup-result-fixture",
        }
    )

    def fire() -> None:
        if _wait_for(record.parent / "release-wakeup-fixture"):
            _own_turn(
                record,
                common,
                session,
                "wakeup-fixture",
                "wakeup fired",
                None,
                wake_prompt="WAKE fired",
            )

    threading.Thread(target=fire, daemon=True).start()


# A turn left open until an in-band interrupt: one the CLI ends on the request, one it never answers.
_ANSWER_BLOCK = {"fixture stream reply": 2}
_INTERRUPTIBLE = frozenset({"fixture interruptible wait", "fixture deaf wait"})
_WAITING: list[tuple[str, str]] = []


def _control(frame: dict[str, object], session: str, workspace: Path) -> None:
    request = frame["request"]
    interrupt = _object(request) and request.get("subtype") == "interrupt"
    if interrupt and _WAITING and _WAITING[0][0] == "fixture deaf wait":
        return
    ok: dict[str, object] = {
        "subtype": "success",
        "request_id": frame["request_id"],
        "response": {},
    }
    _emit({"type": "control_response", "response": ok})
    if _object(request) and request.get("subtype") == "initialize":
        init = {"type": "system", "subtype": "init", "session_id": session, "cwd": str(workspace)}
        _emit(dict(init, model="claude-sonnet-5-5"))
    if interrupt and _WAITING:
        _WAITING.clear()
        aborted = _result(session, subtype="error_during_execution", is_error=True)
        _emit(dict(aborted, terminal_reason="aborted_streaming"))


def _fixture_steering(
    prompt: str, record: Path, common: dict[str, object], session: str, parent: str
) -> tuple[str, dict[str, object] | None]:
    if prompt == "/compact":
        _emit({"type": "system", "subtype": "compact_boundary", "session_id": session})
        return parent, None
    if prompt in {"fixture compact once", "fixture compact twice"}:
        for _ in range(2 if prompt.endswith("twice") else 1):
            _emit({"type": "system", "subtype": "compact_boundary", "session_id": session})
            parent = _absorb_queued(record, common, session, parent, _decode(sys.stdin.readline()))
        return parent, None
    if prompt == "fixture absorb next message":
        return _absorb_queued(record, common, session, parent, _decode(sys.stdin.readline())), None
    if prompt == "fixture absorb two messages":
        # Both inputs are read before either is echoed: only a host that sends without waiting
        # for the first one's acknowledgement gets an answer.
        first, second = _decode(sys.stdin.readline()), _decode(sys.stdin.readline())
        joined = _absorb_queued(record, common, session, parent, first)
        return _absorb_queued(record, common, session, joined, second), None
    if prompt == "fixture defer next message":
        return parent, _decode(sys.stdin.readline())
    return parent, None


def _absorb_queued(
    record: Path, common: dict[str, object], session: str, parent: str, queued: dict[str, object]
) -> str:
    key = queued["uuid"]
    assert isinstance(key, str)
    row = f"absorbed-{key}"
    message = queued["message"]
    assert _object(message)
    _append(
        record,
        dict(
            common,
            type="attachment",
            uuid=row,
            parentUuid=parent,
            attachment={"type": "queued_command", "source_uuid": key, "prompt": message["content"]},
        ),
    )
    _emit(dict(queued, session_id=session))
    return row


def _stdin_frame(
    frame: dict[str, object],
    *,
    record: Path,
    session: str,
    workspace: Path,
    mismatch: bool,
) -> None:
    if frame["type"] == "control_request":
        reported = "00000000-0000-4000-8000-000000000063" if mismatch else session
        _control(frame, reported, workspace)
        return
    if frame["type"] != "user":
        return
    if "uuid" not in frame and _compact_command(frame):
        _emit({"type": "system", "subtype": "compact_boundary", "session_id": session})
        _emit(_result(session, result="", stop_reason=None))
        return
    if "uuid" not in frame:
        frame = {**frame, "uuid": "00000000-0000-4000-8000-00000000c0de"}
    if _ABSORBER:
        _ABSORBER.pop().put(frame)
    else:
        with _TURN:
            _prompt(frame, record, session)


def _compact_command(frame: dict[str, object]) -> bool:
    message = frame.get("message")
    return _object(message) and message.get("content") == "/compact"


def main() -> None:
    if sys.argv[1:] == ["-v"]:
        Path(sys.argv[0]).with_name("version-probe").touch()
        _ = sys.stdout.write("2.1.351 (Claude Code)\n")
        return
    session, resumed = _session()
    workspace = Path.cwd()
    # Like the real CLI: an explicit CLAUDE_CONFIG_DIR wins, otherwise `HOME/.claude`.
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path(os.environ["HOME"]) / ".claude")
    if not config.is_absolute():
        raise RuntimeError("Claude config directory must be absolute")
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(workspace))
    record = config / "projects" / slug / f"{session}.jsonl"
    mode = "resume" if resumed else "new"
    record.parent.mkdir(parents=True, exist_ok=True)
    with (config / "launches").open("a", encoding="utf-8") as stream:
        _ = stream.write(f"{mode} {session} {os.getpid()}\n")
    if resumed and not record.exists():
        # Like the real CLI, which holds no conversation until it has taken an input.
        _ = sys.stdin.readline()
        _ = sys.stderr.write(f"No conversation found with session ID: {session}\n")
        raise SystemExit(1)
    if resumed != record.exists() or "--replay-user-messages" not in sys.argv:
        raise RuntimeError("unexpected resume or delivery flags")
    mismatch = resumed and (config / "resume-mismatch").is_file()
    for line in sys.stdin:
        _stdin_frame(
            _decode(line),
            record=record,
            session=session,
            workspace=workspace,
            mismatch=mismatch,
        )


if __name__ == "__main__":
    main()
