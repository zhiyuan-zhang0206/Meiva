from __future__ import annotations

import json
from pathlib import Path

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.tests.fake_wire import SID, frame, record

STREAMING = Path(__file__).parent / "fixtures" / "streaming"


def _lines(scenario: str, name: str) -> list[dict[str, object]]:
    path = next(
        path
        for path in STREAMING.glob("*/*.jsonl")
        if path.parent.name == scenario and path.name == name
    )
    text = path.read_text()
    rows: list[dict[str, object]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parsed = object_of(json.loads, line)
        assert is_object_dict(parsed)
        rows.append(parsed)
    return rows


def replay_prompt(transcript: Path, request: int, scenario: str) -> None:
    for line in _lines(scenario, "record.jsonl"):
        row = line["row"]
        assert is_object_dict(row)
        if row["type"] != "USER_INPUT":
            record(transcript, row)
    for line in _lines(scenario, "stream.jsonl"):
        if line.get("method") == "session/update":
            params = object_of(json.loads, json.dumps(line["params"]).replace("$session", SID))
            assert is_object_dict(params)
            frame({"method": "session/update", "params": params})
        elif "result" in line:
            frame({"id": request, "result": line["result"]})
