from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import cast

SESSION = "0b5a7b88-d3c7-49c0-89e8-1ba4de1d92d0"
STAMP = "2026-12-12T12:00:00Z"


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


def _prompt(record: Path, req: int, text: str, *, multi_step: bool) -> None:
    rows = record.read_text(encoding="utf-8").splitlines() if record.exists() else []
    step = len(rows)
    answer = f"reply {step // 2 + 1}: {text}"
    rows_to_write = [
        {
            "step_index": step,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "created_at": STAMP,
            "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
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
    if multi_step:
        planner = rows_to_write[-1]
        rows_to_write.insert(1, {**planner, "content": "intermediate planner step"})
        planner["step_index"] = step + 2
    with record.open("a", encoding="utf-8") as stream:
        for row in rows_to_write:
            _ = stream.write(json.dumps(row) + "\n")
    _updated("agent_message_chunk", content={"type": "text", "text": answer})
    _updated("usage_update", used=13, size=1024)
    _frame(
        {
            "id": req,
            "result": {
                "stopReason": "end_turn",
                "usage": {"inputTokens": 10, "outputTokens": 3, "totalTokens": 13},
            },
        }
    )


def main() -> None:
    if sys.argv[1:] != ["acp"]:
        raise ValueError("expected ACP with permission handling enabled")
    home = Path(os.environ["HOME"])
    record = (
        home
        / ".gemini/antigravity-cli/brain"
        / SESSION
        / ".system_generated/logs/transcript_full.jsonl"
    )
    record.parent.mkdir(parents=True, exist_ok=True)
    with (home / "launches").open("a", encoding="utf-8") as log:
        _ = log.write(f"{os.getpid()}\n")
    for line in sys.stdin:
        frame = cast(dict[str, object], json.loads(line))
        method, req = frame["method"], frame.get("id")
        parameters = cast(dict[str, object], frame.get("params"))
        if method == "initialize":
            _frame(
                {"id": req, "result": {"protocolVersion": 1, "agentInfo": {"version": "1.5.30"}}}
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
            _frame({"id": req, "result": {}})
        elif method == "session/prompt":
            prompt = cast(list[dict[str, str]], parameters["prompt"])
            _prompt(
                record, cast(int, req), prompt[0]["text"], multi_step=(home / "multi-step").exists()
            )


if __name__ == "__main__":
    main()
