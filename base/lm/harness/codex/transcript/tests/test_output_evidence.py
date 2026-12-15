from __future__ import annotations

import pytest

from base.lm.harness.codex.transcript.output_evidence import (
    codex_input_timestamp,
    inspect_codex_rows,
)
from base.lm.harness.codex.transcript.tests.support import as_obj, load_lines
from base.lm.harness.session.evidence.model import (
    ConfirmedOutput,
    Indeterminate,
    InputAttempt,
    RecordBinding,
)
from base.lm.harness.session.evidence.record import RecordRow

_THREAD = "0190a000-0000-725d-8802-9bacdb0afceb"
_TURN = "00000000-0000-7000-8000-000000000029"
_KEY = "cid-s1-a"


@pytest.mark.parametrize("fault", [None, "conflicting_content", "foreign_mirror"])
def test_codex_mirrors_preserve_one_native_submission(fault: str | None) -> None:
    lines = load_lines("basic/rollout.jsonl")
    stop = next(
        i
        for i, line in enumerate(lines)
        if line["type"] == "event_msg" and as_obj(line["payload"])["type"] == "task_complete"
    )
    raw = as_obj(lines[5]["payload"])
    native = lines[6]
    metadata = as_obj(raw["internal_chat_message_metadata_passthrough"])
    mirror = {
        **raw,
        "content": [{"type": "input_text", "text": "different"}]
        if fault == "conflicting_content"
        else raw["content"],
        "internal_chat_message_metadata_passthrough": {
            **metadata,
            "turn_id": "other-turn" if fault == "foreign_mirror" else _TURN,
        },
    }
    extended = [
        *lines[:7],
        {"type": "event_msg", "payload": {"type": "token_count", "turn_id": _TURN}},
        {"type": "future_telemetry", "payload": {"turn_id": _TURN}},
        {**lines[5], "payload": mirror},
        {**native, "timestamp": "2026-11-12T08:56:30Z"},
        *lines[7 : stop + 1],
    ]
    rows = [RecordRow(i, i + 1, row) for i, row in enumerate(extended)]
    attempt = InputAttempt(RecordBinding(_THREAD, _THREAD, 1), _KEY, _KEY)
    result = inspect_codex_rows(rows, attempt)
    if fault is None:
        assert isinstance(result.output, ConfirmedOutput)
        assert result.output.segment.segment_id == _TURN
        assert codex_input_timestamp(rows, _KEY, _TURN) == native["timestamp"]
    else:
        assert result.output == Indeterminate("ambiguous")
