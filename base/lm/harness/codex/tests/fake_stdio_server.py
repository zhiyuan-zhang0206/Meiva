# meiva:note
# A minimal JSON-RPC peer over stdio for the transport tests. The test drives it
# through the real StdioAppServer, so framing, id correlation and the approval
# round trip are exercised for real rather than through a fake object.

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import cast


def _bytes_param(message: dict[str, object]) -> int:
    params = message.get("params")
    if not isinstance(params, dict):
        return 0
    typed = cast("dict[str, object]", params)
    value = typed.get("bytes")
    return value if isinstance(value, int) else 0


def write_stderr(message: dict[str, object]) -> None:
    if message["method"] == "stderr_secret":
        value = os.environ["OPENAI_API_KEY"]
        _ = sys.stderr.write(f"OPENAI_API_KEY={value} diagnostic_value={value}\n")
    else:
        _ = sys.stderr.write("x" * _bytes_param(message) + "\nstartup diagnostic\n")
    sys.stderr.flush()


def hold_stderr(path: Path) -> None:
    for _ in range(500):
        if path.exists():
            return
        time.sleep(0.02)


def stderr_request(message: dict[str, object]) -> dict[str, object]:
    if message["method"] != "hold_stderr":
        write_stderr(message)
        return {}
    child = subprocess.Popen(  # noqa: S603
        [sys.executable, __file__, "--hold-stderr", "release-stderr"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
    )
    return {"pid": child.pid}


def open_thread_frames(request_id: object) -> list[dict[str, object]]:
    def notice(method: str, thread: str, **params: object) -> dict[str, object]:
        return {"jsonrpc": "2.0", "method": method, "params": {"threadId": thread, **params}}

    def item(thread: str, body: dict[str, object]) -> dict[str, object]:
        return notice("item/completed", thread, turnId="native-wake", item=body)

    def turn(method: str, thread: str, status: str) -> dict[str, object]:
        return notice(method, thread, turn={"id": "native-wake", "status": status})

    def usage(thread: str, tokens: int) -> dict[str, object]:
        return notice(
            "thread/tokenUsage/updated",
            thread,
            turnId="native-wake",
            tokenUsage={"last": {"inputTokens": tokens, "outputTokens": 4, "cachedInputTokens": 2}},
        )

    return [
        turn("turn/started", "child", "inProgress"),
        turn("turn/completed", "child", "completed"),
        turn("turn/started", "parent", "inProgress"),
        {"jsonrpc": "2.0", "id": request_id, "result": {"thread": {"id": "parent"}}},
        item(
            "parent",
            {
                "type": "collabAgentToolCall",
                "id": "spawn",
                "tool": "spawnAgent",
                "status": "completed",
                "receiverThreadIds": ["child"],
            },
        ),
        item(
            "child",
            {
                "type": "agentMessage",
                "id": "child-reply",
                "text": "private child",
                "phase": "final_answer",
            },
        ),
        usage("child", 999),
        item(
            "parent",
            {
                "type": "agentMessage",
                "id": "parent-reply",
                "text": "native reply",
                "phase": "final_answer",
            },
        ),
        usage("parent", 12),
        turn("turn/completed", "parent", "completed"),
        turn("turn/started", "foreign", "inProgress"),
    ]


def utility_reply(method: str, message: dict[str, object]) -> dict[str, object]:
    if method == "initialize":
        return {"userAgent": "fake-stdio"}
    if method == "trace":
        return {"trace": message.get("trace")}
    return dict(os.environ)


def main() -> None:
    out = sys.stdout

    def send(message: dict[str, object]) -> None:
        out.write(json.dumps(message) + "\n")
        out.flush()

    for line in sys.stdin:
        message = json.loads(line)
        method = message.get("method")
        request_id = message.get("id")
        if method in ("initialize", "trace", "environment"):
            send({"jsonrpc": "2.0", "id": request_id, "result": utility_reply(method, message)})
        elif method in ("thread/start", "thread/resume"):
            _ = out.write(
                "".join(json.dumps(frame) + "\n" for frame in open_thread_frames(request_id))
            )
            out.flush()
        elif method == "emit":
            send({"jsonrpc": "2.0", "method": "test/notification", "params": {"value": 1}})
            send({"jsonrpc": "2.0", "id": request_id, "result": {}})
        elif method == "ask":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": 900,
                    "method": "item/commandExecution/requestApproval",
                    "params": {"command": "echo hi"},
                }
            )
            answer = json.loads(sys.stdin.readline())
            send({"jsonrpc": "2.0", "id": request_id, "result": {"answer": answer.get("result")}})
        elif method == "boom":
            send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32000, "message": "boom"}})
        elif method == "large_reply":
            size = _bytes_param(message)
            send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"thread": {"id": "thread-big", "blob": "x" * size}},
                }
            )
        elif method == "eof_reply":
            size = _bytes_param(message)
            _ = out.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {"eof": True, "blob": "y" * size},
                    }
                )
            )
            out.flush()
            return
        elif method == "unterminated_flood":
            size = _bytes_param(message)
            _ = out.write("x" * size)
            out.flush()
        elif method in ("stderr_secret", "stderr_flood", "hold_stderr"):
            send({"jsonrpc": "2.0", "id": request_id, "result": stderr_request(message)})
        elif method == "hang":
            continue
        elif method == "quit":
            send({"jsonrpc": "2.0", "id": request_id, "result": {}})
            return
        else:
            send({"jsonrpc": "2.0", "id": request_id, "result": {"echo": method}})


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--hold-stderr":
        hold_stderr(Path(sys.argv[2]))
    else:
        main()
