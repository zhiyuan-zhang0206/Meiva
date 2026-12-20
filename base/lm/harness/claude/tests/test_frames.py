from __future__ import annotations

import json

import pytest

from base.lm.harness.claude.frames import (
    ControlRequest,
    ControlRequestError,
    ControlResponse,
    MessageFrame,
    classify,
    control_error_response,
    encode,
    initialize_request,
    interrupt_request,
    stop_task_request,
)


def test_encode_produces_compact_ndjson_bytes() -> None:
    raw = encode({"type": "user", "text": "hello"})
    assert raw == b'{"type":"user","text":"hello"}\n'
    assert json.loads(raw) == {"type": "user", "text": "hello"}


def test_control_request_builders_set_required_subtypes() -> None:
    assert initialize_request("req_1") == {
        "type": "control_request",
        "request_id": "req_1",
        "request": {"subtype": "initialize", "hooks": None},
    }
    assert interrupt_request("req_2") == {
        "type": "control_request",
        "request_id": "req_2",
        "request": {"subtype": "interrupt"},
    }
    assert stop_task_request("req_3", "task-7") == {
        "type": "control_request",
        "request_id": "req_3",
        "request": {"subtype": "stop_task", "task_id": "task-7"},
    }
    assert control_error_response("req_5", "unsupported") == {
        "type": "control_response",
        "response": {
            "subtype": "error",
            "request_id": "req_5",
            "error": "unsupported",
        },
    }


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
        b"{broken\n",
        b"[1, 2, 3]\n",
        b'"just-a-string"\n',
        b"{}\n",
        b'{"type": 123}\n',
        b'{"type": "control_response"}\n',
        b'{"type": "control_response", "response": {"subtype": "success"}}\n',
        b'{"type": "control_request", "request_id": "r1"}\n',
        b"\xff\xfe\n",
    ],
)
def test_classify_fails_closed_on_malformed_frames(bad_line: bytes) -> None:
    with pytest.raises((ValueError, UnicodeDecodeError)):
        _ = classify(bad_line)
