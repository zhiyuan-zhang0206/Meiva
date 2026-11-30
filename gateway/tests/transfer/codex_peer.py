import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

THREAD = "01a20000-1234-7000-a000-000000000001"
TURN = "01a20000-1234-7000-a000-000000000002"
REPLY = "MEIVA_HIDE_FROM_USER\nTransfer wake received."


def record_path(codex_home: Path, thread: str) -> Path:
    return codex_home / "sessions" / "2026" / "11" / "30" / f"rollout-transfer-{thread}.jsonl"


def _send(frame: dict[str, object]) -> None:
    _ = sys.stdout.write(json.dumps({"jsonrpc": "2.0", **frame}) + "\n")
    _ = sys.stdout.flush()


def _record(kind: str, payload: dict[str, object]) -> dict[str, object]:
    return {"type": kind, "timestamp": datetime.now(UTC).isoformat(), "payload": payload}


def _turn(record: Path, request_id: object, params: dict[str, object]) -> None:
    scope = {"threadId": THREAD, "turnId": TURN}
    turn = {"id": TURN, "rootTurnId": TURN, "status": "inProgress"}
    user = {
        "type": "userMessage",
        "id": "user",
        "clientId": params["clientUserMessageId"],
        "content": params["input"],
    }
    assistant = {"type": "agentMessage", "id": "reply", "text": REPLY, "phase": "final_answer"}
    _write_turn(record, user)
    _send({"id": request_id, "result": {"turn": turn}})
    _send({"method": "turn/started", "params": {**scope, "turn": turn}})
    for item in (user, assistant):
        _send({"method": "item/completed", "params": {**scope, "item": item}})
    _send(
        {
            "method": "turn/completed",
            "params": {**scope, "turn": {**turn, "status": "completed"}},
        }
    )


def _write_turn(record: Path, user: dict[str, object]) -> None:
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    scope = {"turn_id": TURN, "root_turn_id": TURN}
    attribution = {**scope, "parent_turn_id": None, "turn_trigger": None}
    timing = {"started_at_ms": now_ms, "completed_at_ms": now_ms}
    entries = (
        _record("event_msg", {"type": "task_started", **scope, "turn_attribution": attribution}),
        _record(
            "event_msg",
            {
                "type": "item_completed",
                **scope,
                **timing,
                "item": {
                    "type": "UserMessage",
                    "id": user["id"],
                    "client_id": user["clientId"],
                    "content": user["content"],
                },
            },
        ),
        _record(
            "event_msg",
            {
                "type": "item_completed",
                **scope,
                **timing,
                "item": {
                    "type": "AgentMessage",
                    "id": "reply",
                    "content": [{"type": "Text", "text": REPLY}],
                    "phase": "final_answer",
                },
            },
        ),
        _record("event_msg", {"type": "task_complete", **scope, "last_agent_message": REPLY}),
    )
    with record.open("a", encoding="utf-8") as out:
        _ = out.writelines(json.dumps(entry) + "\n" for entry in entries)


def main() -> None:
    record = record_path(Path(os.environ["CODEX_HOME"]), THREAD)
    for line in sys.stdin:
        request = cast("dict[str, object]", json.loads(line))
        request_id = request.get("id")
        if request_id is None:
            continue
        params = cast("dict[str, object]", request.get("params", {}))
        match request.get("method"):
            case "initialize":
                _send({"id": request_id, "result": {"userAgent": "transfer-fixture"}})
            case "thread/start":
                record.parent.mkdir(parents=True, exist_ok=True)
                meta = _record("session_meta", {"id": THREAD, "cwd": params["cwd"]})
                _ = record.write_text(json.dumps(meta) + "\n", encoding="utf-8")
                _send(
                    {"id": request_id, "result": {"thread": {"id": THREAD, "cwd": params["cwd"]}}}
                )
            case "turn/start":
                _turn(record, request_id, params)
            case _:
                raise AssertionError(f"unexpected request method: {request.get('method')}")


if __name__ == "__main__":
    main()
