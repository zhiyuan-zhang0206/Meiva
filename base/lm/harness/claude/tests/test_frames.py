from __future__ import annotations

import pytest

from base.lm.harness.claude.frames import (
    ControlRequest,
    ControlRequestError,
    ControlResponse,
    MessageFrame,
    classify,
    encode,
)


def test_classify_handles_control_messages_and_ignored_frames() -> None:
    assert classify(b"   \n") is None
    assert classify(encode({"type": "control_cancel_request", "request_id": "r1"})) is None
    assert classify(encode({"type": "transcript_mirror"})) is None

    ok = classify(
        encode(
            {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": "r1",
                    "response": {"account": {"email": "a@example.com"}},
                },
            }
        )
    )
    assert isinstance(ok, ControlResponse)
    assert ok.outcome() == {"account": {"email": "a@example.com"}}

    err = classify(
        encode(
            {
                "type": "control_response",
                "response": {
                    "subtype": "error",
                    "request_id": "r2",
                    "error": "boom",
                },
            }
        )
    )
    assert isinstance(err, ControlResponse)
    outcome = err.outcome()
    assert isinstance(outcome, ControlRequestError)
    assert "boom" in str(outcome)

    inbound = classify(
        encode(
            {
                "type": "control_request",
                "request_id": "cli_1",
                "request": {"subtype": "can_use_tool"},
            }
        )
    )
    assert isinstance(inbound, ControlRequest)
    assert inbound.request_id == "cli_1"
    assert inbound.subtype == "can_use_tool"


def test_classify_tolerates_unknown_top_level_frame_types() -> None:
    frame = classify(encode({"type": "future_cli_event", "payload": {"k": 1}}))
    assert frame == MessageFrame(data={"type": "future_cli_event", "payload": {"k": 1}})


@pytest.mark.parametrize(
    "bad_line",
    [
        b"not json\n",
        b"{}\n",
        b'{"type": "control_response"}\n',
    ],
)
def test_classify_fails_closed_on_malformed_frames(bad_line: bytes) -> None:
    with pytest.raises((ValueError, UnicodeDecodeError)):
        _ = classify(bad_line)
