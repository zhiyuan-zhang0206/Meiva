from __future__ import annotations

import base64
import json
import os
import queue
import re
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep
from typing import TypeGuard, cast


def _object(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


def _decode(line: str) -> dict[str, object]:
    value = cast(object, json.loads(line))
    if not _object(value):
        raise TypeError("expected JSON object")
    return value


_STDOUT = threading.Lock()
# meiva:note
# Like the real CLI, a stdin input that arrives while the CLI runs a turn of its own waits for that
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


def _previous_turns(record: Path) -> tuple[str | None, int]:
    parent, count = None, 0
    if not record.exists():
        return parent, count
    with record.open(encoding="utf-8") as rows:
        for line in rows:
            row = _decode(line)
            if row.get("type") == "assistant" and isinstance(key := row.get("uuid"), str):
                parent, count = key, count + 1
    return parent, count


def _sdk_roundtrip(target: str) -> str:
    program = """
import json
import os
import socket
import sys

for key in (
    "MEIVA_CLUSTER_SECRET", "MEIVA_NODE_GATEWAY_TOKEN", "MEIVA_HARNESS_HANDLE",
    "MEIVA_DB_URL", "MEIVA_REDIS_URL",
):
    assert not os.environ.get(key), key
import meiva
from base.agents.incarnation.host_sdk import HostSDKError
from base.host.env.boot_policy import PLACEHOLDER_DB_URL
assert os.environ.get("MEIVA_DB_URL") in (None, PLACEHOLDER_DB_URL)
assert meiva.files.read("sdk-fixture.txt") == "registered workspace"
alias, _, target = sys.argv[1].partition(":")
assert meiva.self.AGENT_ID == 42
meiva.agents.send_message(int(alias), "hello through SDK", operation_key="fixture-sdk-send")
meiva.agents.send_message(target, "hello through SDK", operation_key="fixture-sdk-send")
try:
    meiva.agents.send_message(999, "unknown", operation_key="fixture-absent-number")
except HostSDKError as error:
    assert "unknown_alias" in str(error)
else:
    raise AssertionError("unknown number was accepted")
try:
    meiva.agents.send_message(target, "changed", operation_key="fixture-sdk-send")
except HostSDKError as error:
    assert "operation_conflict" in str(error)
else:
    raise AssertionError("changed operation key was accepted")
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
    client.connect(os.environ["MEIVA_HOST_SDK_SOCKET"])
    body = {
        "action": "send", "source": target, "target": target,
        "operation_key": "forged-source", "content": "wrong source",
    }
    client.sendall(json.dumps(body).encode() + bytes([10]))
    with client.makefile("rb") as reply:
        assert json.loads(reply.readline()) == {"result": "refused", "reason": "invalid_request"}
print(meiva.self.AGENT_UUID)
"""
    result = subprocess.run(  # noqa: S603 - trusted fixture interpreter and fixed SDK program
        [os.environ["MEIVA_PYTHON"], "-I", "-c", program, target],
        text=True,
        timeout=15,
        capture_output=True,
        check=False,
    )
    return (result.stdout if result.returncode == 0 else result.stderr).strip()


def _sdk_ask() -> str:
    program = """
import os
import meiva
from pathlib import Path
from base.agents.incarnation.host_sdk import HostSDKClient
from base.api_contracts.ask import parse_ask_items

questions = [
    {"title": "Fixture text question", "note_suggestion": "A suggested answer"},
    {"title": "Fixture choice question", "type": "multi_select",
     "options": [{"id": "one", "label": "One"}, {"id": "two", "label": "Two"}]},
]
ids = meiva.ui.ask(questions)
client = HostSDKClient(Path(os.environ["MEIVA_HOST_SDK_SOCKET"]))
closed = client.ask(parse_ask_items([{"title": "Withdraw this"}]), operation_key="test-withdraw")
assert closed == client.ask(parse_ask_items([{"title": "Withdraw this"}]), operation_key="test-withdraw")
meiva.ui.close_question(closed[0])
meiva.ui.close_question(closed[0])
assert len(ids) == 2
print("Fixture questions created")
"""
    result = subprocess.run(  # noqa: S603 - trusted fixture interpreter and fixed SDK program
        [os.environ["MEIVA_PYTHON"], "-I", "-c", program],
        text=True,
        timeout=15,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    return result.stdout.strip()


def _stream_fixture(record: Path, session: str, key: str) -> str:
    def stream(event: dict[str, object], *, child: bool = False) -> None:
        _emit(
            {
                "type": "stream_event",
                "session_id": session,
                "uuid": key,
                "parent_tool_use_id": "fixture-child" if child else None,
                "event": event,
            }
        )

    def start(index: int, *, child: bool = False) -> None:
        stream(
            {"type": "content_block_start", "index": index, "content_block": {"type": "text"}},
            child=child,
        )

    def text(index: int, chunk: str, *, child: bool = False) -> None:
        stream(
            {
                "type": "content_block_delta",
                "index": index,
                "delta": {"type": "text_delta", "text": chunk},
            },
            child=child,
        )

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
    release = record.parent / "release-stream-fixture"
    end = monotonic() + 20
    while not release.is_file():
        if monotonic() >= end:
            raise TimeoutError("live Chat test did not release the provider")
        sleep(0.01)
    stream({"type": "content_block_stop", "index": 2})
    return "MEIVA_DISPLAY_TO_USER\nfirst second"


def _fixture_response(prompt: str, record: Path, session: str, key: str) -> str:
    return _sdk_ask() if prompt == "fixture ask user" else _stream_fixture(record, session, key)


def _work_fixture(record: Path, common: dict[str, object], key: str, prompt: str) -> str:
    live = prompt != "fixture legacy work"
    identifiers = tuple(
        f"fixture-provider-secret-{i}" for i in range(129 if prompt == "fixture long work" else 1)
    )
    use = f"tool-use-{key}"
    result = f"tool-result-{key}"
    call = {
        "id": f"message-{use}",
        "role": "assistant",
        "model": "claude-sonnet-5-5",
        "stop_reason": "tool_use",
        "content": [
            {
                "type": "tool_use",
                "id": identifier,
                "name": "WebSearch",
                "input": {"query": "fixture-private-query"},
            }
            for identifier in identifiers
        ],
    }
    _append(record, dict(common, type="assistant", uuid=use, parentUuid=key, message=call))
    if live:
        _emit({"type": "assistant", "message": call, "session_id": common["sessionId"]})
        deadline = monotonic() + 20
        while not (record.parent / "release-work-fixture").is_file():
            if monotonic() >= deadline:
                raise TimeoutError("live work test did not release the provider")
            sleep(0.01)
    message = {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": identifier,
                "is_error": False,
                "content": "fixture-private-result",
            }
            for identifier in identifiers
        ],
    }
    _append(record, dict(common, type="user", uuid=result, parentUuid=use, message=message))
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
    credential_keys = (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "OPENAI_API_KEY",
        "MEIVA_CLUSTER_SECRET",
    )
    leaked = any(os.environ.get(name) for name in credential_keys)
    proxy = os.environ.get("HTTPS_PROXY")
    return (
        "explicit proxy and no ambient credentials"
        if (proxy == "https://fixture.invalid:8443" and not leaked)
        else "unexpected provider environment"
    )


def _sdk_home_reply() -> str:
    # The home a `meiva` process started from the CLI's shell resolves: the same interpreter
    # wrapper and environment the SDK runs with.
    resolved = subprocess.run(  # noqa: S603 - the fixture runs the interpreter the host launched it with
        [
            os.environ["MEIVA_PYTHON"],
            "-c",
            "from base.paths.home import resolve_meiva_home; print(resolve_meiva_home())",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return resolved.stdout.strip()


def _permission_reply() -> str:
    mode = sys.argv[sys.argv.index("--permission-mode") + 1]
    managed = os.environ.get("CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST") == "1"
    scrubbed = os.environ.get("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB") == "1"
    allowed = (
        sys.argv[sys.argv.index("--allowedTools") + 1].split(",")
        if "--allowedTools" in sys.argv
        else []
    )
    mcp = sys.argv[sys.argv.index("--mcp-config") + 1] if "--mcp-config" in sys.argv else ""
    instruction = " ".join(sys.argv)
    return json.dumps(
        {
            "mode": "default" if scrubbed else mode,
            "host_mcp": "meiva_host" in mcp,
            "codeact": "Meiva Python SDK (CodeAct)" in instruction,
            "send_advertised": "meiva.agents.send_message(" in instruction,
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
    request = prompt.rsplit("\n\n", 1)[-1]
    if request not in {"publish a file link", "keep a file link private"}:
        return None
    marker = "MEIVA_DISPLAY_TO_USER" if request == "publish a file link" else "MEIVA_HIDE_FROM_USER"
    report = Path.cwd().parent / "artifacts" / "live report.md"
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


def _emit_rate_limits(prompt: str, session: str) -> None:
    if prompt not in ("fixture quotas", "fixture unified quotas"):
        return
    if prompt == "fixture unified quotas":
        _emit(
            {
                "type": "rate_limit_event",
                "uuid": "fixture-unified",
                "session_id": session,
                "rate_limit_info": {
                    "status": "allowed",
                    "resetsAt": 1797861600,
                    "rateLimitType": "seven_day",
                    "unifiedWindows": {
                        "five_hour": {
                            "utilization": 0.15,
                            "resetsAt": 1797800000,
                            "status": "allowed",
                        },
                        "seven_day": {
                            "utilization": 1.0,
                            "resetsAt": 1797861600,
                            "status": "rejected",
                        },
                    },
                },
            }
        )
        return
    for session_id, limit, utilization in [
        ("different-session", "weekly", 1),
        (session, "seven_day", 0.25),
    ]:
        _emit(
            {
                "type": "rate_limit_event",
                "uuid": "fixture-" + limit,
                "session_id": session_id,
                "rate_limit_info": {
                    "status": "allowed",
                    "rateLimitType": limit,
                    "utilization": utilization,
                },
            }
        )


def _prompt(inbound: dict[str, object], record: Path, session: str) -> None:
    parent, count = _previous_turns(record)
    content = inbound["message"]
    if not _object(content):
        raise TypeError("expected the input message")
    prompt, images = _input_blocks(content.get("content"))
    _assert_inline_image(prompt, images)
    common: dict[str, object] = {
        "sessionId": session,
        "timestamp": datetime.now(UTC).isoformat(),
        "isSidechain": False,
    }
    key = inbound["uuid"]
    if not isinstance(key, str):
        raise TypeError("expected an input UUID")
    _append(
        record, dict(common, type="user", uuid=key, parentUuid=parent, message=inbound["message"])
    )
    _emit(dict(inbound, session_id=session))
    answer = _reply_to_attachment(prompt) or f"reply {count + 1}: {prompt}"
    if prompt == "disconnect":
        raise SystemExit(3)
    if prompt in {"wait", *_INTERRUPTIBLE}:
        _WAITING[:] = [(prompt, session)] if prompt in _INTERRUPTIBLE else []
        return
    answer = _fixture_answer(prompt, answer, record, common, session, key)
    stop_parent = (
        _work_fixture(record, common, key, prompt)
        if prompt in {"fixture work step", "fixture legacy work", "fixture long work"}
        else key
    )
    stop_parent, deferred = _fixture_steering(prompt, record, common, session, stop_parent)
    message = {
        "role": "assistant",
        "id": f"msg-{key}",
        "model": "claude-sonnet-5-5",
        "stop_reason": "end_turn",
        "content": [{"type": "text", "text": answer}],
    }
    if prompt != "omit transcript stop":
        _append(
            record,
            dict(
                common,
                type="assistant",
                uuid="stop-" + key,
                parentUuid=stop_parent,
                message=message,
            ),
        )
    _emit({"type": "assistant", "message": message, "session_id": session})
    _emit(
        {
            "type": "result",
            "subtype": "success",
            "duration_ms": 1,
            "duration_api_ms": 1,
            "is_error": False,
            "num_turns": 1,
            "session_id": session,
            "result": answer,
            "stop_reason": "end_turn",
            "usage": {},
        }
    )

    _revive_fixture(deferred, record, session)


def _fixture_answer(
    prompt: str, answer: str, record: Path, common: dict[str, object], session: str, key: str
) -> str:
    if "\n\n" in prompt:
        answer = {
            "render public fixture": "MEIVA_DISPLAY_TO_USER\npublic fixture reply",
            "render private fixture": "MEIVA_HIDE_FROM_USER\nprivate fixture reply",
            "render unmarked fixture": "unmarked fixture reply",
        }.get(prompt.rsplit("\n\n", 1)[-1], answer)
    answer = _reply_with_file_link(prompt) or answer
    if prompt.startswith("sdk send to "):
        answer = _sdk_roundtrip(prompt.removeprefix("sdk send to "))
    if prompt in {"fixture ask user", "fixture stream reply"}:
        answer = _fixture_response(prompt, record, session, key)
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
    "fixture background bash": (
        "bash-fixture",
        "local_bash",
        "fixture background command",
        "release-bash-fixture",
        "background bash done",
    ),
}


def _wait_for(release: Path) -> bool:
    deadline = monotonic() + 30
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
    parent, _ = _previous_turns(record)
    if origin is not None:
        opening = dict(
            common,
            type="user",
            uuid=f"opening-{name}",
            parentUuid=parent,
            promptId=f"prompt-{name}",
            origin=origin,
            message={"role": "user", "content": f"<task-notification>{name}</task-notification>"},
            timestamp=datetime.now(UTC).isoformat(),
        )
        _append(record, opening)
        parent = opening["uuid"]
    elif wake_prompt is not None:
        opening = dict(
            common,
            type="user",
            uuid=f"opening-{name}",
            parentUuid=parent,
            promptId=f"prompt-{name}",
            isMeta=True,
            turnOrigin="scheduled",
            wakeupSource="loop_wakeup",
            message={"role": "user", "content": wake_prompt},
            timestamp=datetime.now(UTC).isoformat(),
        )
        _append(record, opening)
        parent = opening["uuid"]
    if absorb is not None:
        parent = _tool_boundary(record, common, session, name, parent)
        parent = _absorb_queued(record, common, session, parent, absorb.get(timeout=30))
    message = {
        "role": "assistant",
        "id": f"msg-{name}",
        "model": "claude-sonnet-5-5",
        "stop_reason": "end_turn",
        "content": [{"type": "text", "text": answer}],
    }
    row = dict(common, type="assistant", uuid=name, parentUuid=parent)
    _append(record, dict(row, message=message, timestamp=datetime.now(UTC).isoformat()))
    _emit({"type": "assistant", "message": message, "session_id": session})
    if hold is not None:
        _ = _wait_for(hold)
    result: dict[str, object] = {
        "type": "result",
        "subtype": "success",
        "duration_ms": 1,
        "duration_api_ms": 1,
        "is_error": False,
        "num_turns": 1,
        "session_id": session,
        "result": answer,
        "stop_reason": "end_turn",
        "usage": {},
    }
    if origin is not None:
        result["origin"] = origin
    _emit(result)


def _tool_boundary(
    record: Path, common: dict[str, object], session: str, name: str, parent: object
) -> str:
    """A tool call and its result inside the turn: the boundary where the CLI joins a queued input."""
    call = {"type": "tool_use", "id": f"toolu-{name}", "name": "Read", "input": {"path": "x"}}
    message = {
        "role": "assistant",
        "id": f"msg-call-{name}",
        "model": "claude-sonnet-5-5",
        "stop_reason": "tool_use",
        "content": [call],
    }
    now = datetime.now(UTC).isoformat()
    _append(
        record,
        dict(
            common,
            type="assistant",
            uuid=f"call-{name}",
            parentUuid=parent,
            message=message,
            timestamp=now,
        ),
    )
    _emit({"type": "assistant", "message": message, "session_id": session})
    returned = {"type": "tool_result", "tool_use_id": f"toolu-{name}", "content": "read"}
    result = {"role": "user", "content": [returned]}
    _append(
        record,
        dict(
            common,
            type="user",
            uuid=f"result-{name}",
            parentUuid=f"call-{name}",
            message=result,
            timestamp=now,
        ),
    )
    _emit({"type": "user", "message": result, "session_id": session, "uuid": f"result-{name}"})
    return f"result-{name}"


def _start_background_task(
    record: Path, common: dict[str, object], session: str, prompt: str
) -> None:
    task_id, task_type, description, release, answer = _BACKGROUND_FIXTURES[prompt]
    task = {"task_id": task_id, "session_id": session}
    _emit(
        dict(
            task,
            type="system",
            subtype="task_started",
            description=description,
            uuid=f"task-started-{task_id}",
            task_type=task_type,
        )
    )

    def finish() -> None:
        if not _wait_for(record.parent / release):
            return
        absorb: queue.Queue[dict[str, object]] | None = None
        if task_id == "absorb-fixture":
            absorb = queue.Queue()
            _ABSORBER.append(absorb)
        _emit(dict(task, type="system", subtype="task_updated", patch={"status": "completed"}))
        _emit(
            dict(
                task,
                type="system",
                subtype="task_notification",
                status="completed",
                output_file=f"/tasks/{task_id}.output",
                summary=f"{description} finished",
                uuid=f"task-notification-{task_id}",
            )
        )
        origin: dict[str, object] = {"kind": "task-notification", "producer": "session-task"}
        hold = record.parent / "release-answer-fixture" if task_id == "held-fixture" else None
        _own_turn(record, common, session, f"answer-{task_id}", answer, origin, hold, absorb=absorb)

    threading.Thread(target=finish, daemon=True).start()


def _schedule_wakeup(record: Path, common: dict[str, object], session: str) -> None:
    call: dict[str, object] = {
        "type": "tool_use",
        "id": "toolu_wakeup_fixture",
        "name": "ScheduleWakeup",
        "input": {"delaySeconds": 60, "prompt": "WAKE fired", "reason": "fixture", "noop": False},
    }
    message = {
        "role": "assistant",
        "id": "msg-wakeup-call",
        "model": "claude-sonnet-5-5",
        "content": [call],
    }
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
            # No `scheduledFor`: this process's wall clock is not the host's under `--clock-at`,
            # so the host dates the timer from the delay in the content.
            "tool_use_result": {
                "clampedDelaySeconds": 60,
                "wasClamped": False,
            },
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
_INTERRUPTIBLE = frozenset({"fixture interruptible wait", "fixture deaf wait"})
_WAITING: list[tuple[str, str]] = []


def _control(frame: dict[str, object], session: str, workspace: Path) -> None:
    request = frame["request"]
    interrupt = _object(request) and request.get("subtype") == "interrupt"
    if interrupt and _WAITING and _WAITING[0][0] == "fixture deaf wait":
        return
    _emit(
        {
            "type": "control_response",
            "response": {"subtype": "success", "request_id": frame["request_id"], "response": {}},
        }
    )
    if _object(request) and request.get("subtype") == "initialize":
        _emit(
            {
                "type": "system",
                "subtype": "init",
                "session_id": session,
                "cwd": str(workspace),
                "model": "claude-sonnet-5-5",
            }
        )
    if interrupt and _WAITING:
        _WAITING.clear()
        _emit(
            {
                "type": "result",
                "subtype": "error_during_execution",
                "duration_ms": 1,
                "duration_api_ms": 1,
                "is_error": True,
                "num_turns": 1,
                "session_id": session,
                "terminal_reason": "aborted_streaming",
                "usage": {},
            }
        )


def _revive_fixture(deferred: dict[str, object] | None, record: Path, session: str) -> None:
    if deferred is not None:
        _prompt(deferred, record, session)


def _fixture_steering(
    prompt: str, record: Path, common: dict[str, object], session: str, parent: str
) -> tuple[str, dict[str, object] | None]:
    if prompt == "fixture absorb next message":
        return _absorb_next(record, common, session, parent), None
    if prompt == "fixture absorb two messages":
        # Both inputs are read before either is echoed: only a host that sends without waiting
        # for the first one's acknowledgement gets an answer.
        first, second = _decode(sys.stdin.readline()), _decode(sys.stdin.readline())
        joined = _absorb_queued(record, common, session, parent, first)
        return _absorb_queued(record, common, session, joined, second), None
    if prompt == "fixture defer next message":
        return parent, _decode(sys.stdin.readline())
    return parent, None


def _absorb_next(record: Path, common: dict[str, object], session: str, parent: str) -> str:
    return _absorb_queued(record, common, session, parent, _decode(sys.stdin.readline()))


def _absorb_queued(
    record: Path, common: dict[str, object], session: str, parent: str, queued: dict[str, object]
) -> str:
    key = queued["uuid"]
    assert isinstance(key, str)
    row = f"absorbed-{key}"
    _append(
        record,
        dict(
            common,
            type="attachment",
            uuid=row,
            parentUuid=parent,
            attachment={"type": "queued_command", "source_uuid": key, "prompt": "added request"},
        ),
    )
    _emit(dict(queued, session_id=session))
    return row


def main() -> None:
    if sys.argv[1:] == ["-v"]:
        _ = sys.stdout.write("2.1.351 (Claude Code)\n")
        return
    session, resumed = _session()
    workspace = Path.cwd()
    config = Path(os.environ["CLAUDE_CONFIG_DIR"])
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(workspace))
    record = config / "projects" / slug / f"{session}.jsonl"
    if resumed != record.exists() or "--replay-user-messages" not in sys.argv:
        raise RuntimeError("unexpected resume or delivery flags")
    record.parent.mkdir(parents=True, exist_ok=True)
    mode = "resume" if resumed else "new"
    with (config / "launches").open("a", encoding="utf-8") as stream:
        _ = stream.write(f"{mode} {session} {os.getpid()}\n")
    for line in sys.stdin:
        frame = _decode(line)
        if frame["type"] == "control_request":
            _control(frame, session, workspace)
        if frame["type"] == "user" and _ABSORBER:
            _ABSORBER.pop().put(frame)
        elif frame["type"] == "user":
            with _TURN:
                _prompt(frame, record, session)


if __name__ == "__main__":
    main()
