from __future__ import annotations

import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import cast


def _emit(value: dict[str, object]) -> None:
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


def _prompt(inbound: dict[str, object], record: Path, session: str) -> None:
    prior = record.read_text(encoding="utf-8").splitlines() if record.exists() else []
    parent = cast(dict[str, object], json.loads(prior[-1]))["uuid"] if prior else None
    content = inbound["message"]
    if not isinstance(content, dict):
        raise TypeError("expected an input message")
    prompt = cast(dict[str, object], content).get("content")
    if not isinstance(prompt, str):
        raise TypeError("expected one text input")
    common = {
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
    if prompt == "disconnect":
        raise SystemExit(3)
    if prompt == "wait":
        return
    answer = f"reply {len(prior) // 2 + 1}: {prompt}"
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
            dict(common, type="assistant", uuid="stop-" + key, parentUuid=key, message=message),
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
        frame = cast(dict[str, object], json.loads(line))
        if frame["type"] == "control_request":
            _emit(
                {
                    "type": "control_response",
                    "response": {
                        "subtype": "success",
                        "request_id": frame["request_id"],
                        "response": {},
                    },
                }
            )
            request = frame["request"]
            if (
                isinstance(request, dict)
                and cast(dict[str, object], request).get("subtype") == "initialize"
            ):
                _emit(
                    {
                        "type": "system",
                        "subtype": "init",
                        "session_id": session,
                        "cwd": str(workspace),
                        "model": "claude-sonnet-5-5",
                    }
                )
        if frame["type"] == "user":
            _prompt(frame, record, session)


if __name__ == "__main__":
    main()
