"""A `codex app-server` that answers every input, installed under any path as an executable.

An input with `fixture-hold` in its text ends its turn once `$HOME/release` exists. One with `fixture-background`
leaves a command running.
"""

import json
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

_HOME = Path(os.environ["HOME"])
_THREAD = "00000000-0000-0000-0000-000000000007"
_RECORD = _HOME / f".codex/sessions/2026/12/18/rollout-2026-12-18T00-00-00-{_THREAD}.jsonl"
_MS = 1797033600000


def _send(**frame: object) -> None:
    _ = sys.stdout.write(json.dumps(frame) + "\n")
    _ = sys.stdout.flush()


def _record(kind: str, **payload: object) -> None:
    _RECORD.parent.mkdir(parents=True, exist_ok=True)
    row = {"type": kind, "timestamp": "2026-12-18T00:00:00Z", "payload": payload}
    with _RECORD.open("a", encoding="utf-8") as stream:
        _ = stream.write(json.dumps(row) + "\n")


def _item(turn: str, **item: object) -> None:
    span = {"started_at_ms": _MS, "completed_at_ms": _MS + 1}
    _record("event_msg", type="item_completed", turn_id=turn, thread_id=_THREAD, item=item, **span)


def _run_turn(turn: str, key: str, content: Sequence[dict[str, object]]) -> None:
    text = " ".join(part for block in content if isinstance(part := block.get("text"), str))
    where = {"threadId": _THREAD, "turnId": turn}
    if not _RECORD.exists():
        _record("session_meta", id=_THREAD)
    ids = {"turn_id": turn, "root_turn_id": turn}
    source = {**ids, "parent_turn_id": None, "turn_trigger": None}
    _record("event_msg", type="task_started", turn_attribution=source, **ids)
    _item(turn, type="UserMessage", id=f"input-{key}", client_id=key, content=content)
    user = {"type": "userMessage", "id": f"input-{key}", "clientId": key}
    _send(method="item/completed", params={**where, "item": user})
    if "fixture-background" in text:
        _ = subprocess.Popen(
            ["/bin/sleep", "300"], stdin=subprocess.DEVNULL, stdout=2, start_new_session=True
        )
        command = {"type": "commandExecution", "id": "exec-1", "command": "a dev server"}
        command = {**command, "cwd": str(Path.cwd()), "status": "inProgress"}
        _send(method="item/started", params={**where, "item": command})
    while "fixture-hold" in text and not (_HOME / "release").exists():
        time.sleep(0.02)
    reply = "MEIVA_DISPLAY_TO_USER\ndone"
    answer = [{"type": "Text", "text": reply}]
    _item(turn, type="AgentMessage", id=f"reply-{turn}", phase="final_answer", content=answer)
    _record("event_msg", type="task_complete", last_agent_message=reply, **ids)
    ended: dict[str, object] = {"id": turn, "status": "completed", "durationMs": 5, "items": []}
    _send(method="turn/completed", params={"threadId": _THREAD, "turn": ended})


def _main() -> None:
    for line in sys.stdin:
        frame = object_of(json.loads, line)
        if not is_object_dict(frame) or "id" not in frame:
            continue
        frame_id, method, params = frame["id"], frame.get("method"), frame.get("params")
        if method in ("thread/start", "thread/resume"):
            with (_HOME / "opened").open("a", encoding="utf-8") as stream:
                _ = stream.write(f"{method}\n")
            result: dict[str, object] = {"thread": {"id": _THREAD, "cwd": str(Path.cwd())}}
        elif method == "turn/start":
            assert is_object_dict(params)
            key, raw_content = params["clientUserMessageId"], params["input"]
            assert isinstance(key, str) and is_object_list(raw_content)
            content = [block for block in raw_content if is_object_dict(block)]
            assert len(content) == len(raw_content)
            turn = str(uuid4())
            _send(id=frame_id, result={"turn": {"id": turn, "status": "inProgress"}})
            _run_turn(turn, key, content)
            continue
        else:
            result = {}
        _send(id=frame_id, result=result)


if __name__ == "__main__":
    _main()
