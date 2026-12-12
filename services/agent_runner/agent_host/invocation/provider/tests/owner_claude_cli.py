from __future__ import annotations

import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeGuard, cast


def _object(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


def _decode(line: str) -> dict[str, object]:
    value = cast(object, json.loads(line))
    if not _object(value):
        raise TypeError("expected JSON object")
    return value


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


def _prompt(inbound: dict[str, object], record: Path, session: str) -> None:
    parent, count = _previous_turns(record)
    content = inbound["message"]
    if not _object(content) or not isinstance(prompt := content.get("content"), str):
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
    answer = f"reply {count + 1}: {prompt}"
    if prompt == "check provider environment":
        credential_keys = (
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "OPENAI_API_KEY",
            "MEIVA_CLUSTER_SECRET",
        )
        leaked = any(os.environ.get(name) for name in credential_keys)
        proxy = os.environ.get("HTTPS_PROXY")
        answer = (
            "explicit proxy and no ambient credentials"
            if (proxy == "https://fixture.invalid:8443" and not leaked)
            else "unexpected provider environment"
        )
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
        frame = _decode(line)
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
        if frame["type"] == "user":
            _prompt(frame, record, session)


if __name__ == "__main__":
    main()
