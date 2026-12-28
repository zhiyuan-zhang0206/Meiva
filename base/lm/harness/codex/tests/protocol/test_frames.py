from __future__ import annotations

import json

from base.lm.harness.codex.frames import (
    JsonObject,
    JsonRpcError,
    Notification,
    Reply,
    ServerRequest,
    classify,
)


def test_a_frame_with_an_id_and_a_method_is_a_request_of_the_servers() -> None:
    line = (
        b'{"jsonrpc":"2.0","id":3,"method":"item/commandExecution/requestApproval",'
        b'"params":{"command":"rm -rf build"}}'
    )
    assert classify(line) == ServerRequest(
        3, "item/commandExecution/requestApproval", {"command": "rm -rf build"}
    )


def test_a_frame_with_a_method_alone_is_a_notification() -> None:
    assert classify(
        b'{"jsonrpc":"2.0","method":"turn/started","params":{"turn":{"id":"t-1"}}}'
    ) == (Notification("turn/started", {"turn": {"id": "t-1"}}))


def test_an_integer_id_alone_is_a_reply_and_keeps_its_whole_frame() -> None:
    frame: JsonObject = {"jsonrpc": "2.0", "id": 9, "result": {"thread": {"id": "thread-1"}}}
    assert classify(json.dumps(frame).encode()) == Reply(9, frame)


def test_a_line_that_says_nothing_is_dropped() -> None:
    assert classify(b"not json") is None
    assert classify(b"") is None
    assert classify(b"[1, 2]") is None
    assert classify(b"null") is None
    assert classify(b"\xff\xfe not text") is None
    assert classify(b'{"method":"' + b"\x80" + b'"}') is None
    assert classify(b"[" * 200_000) is None
    assert classify(b'{"jsonrpc":"2.0","id":"abc","result":{}}') is None
    assert classify(b'{"jsonrpc":"2.0","id":true,"result":{}}') is None


def test_a_reply_carries_the_refusal_it_answered_with() -> None:
    outcome = Reply(
        1,
        {
            "id": 1,
            "error": {"code": -32600, "message": "thread not found", "data": {"why": "gone"}},
        },
    ).outcome()
    assert isinstance(outcome, JsonRpcError)
    assert (outcome.code, outcome.message, outcome.data) == (
        -32600,
        "thread not found",
        {"why": "gone"},
    )
    assert str(outcome) == "app-server error -32600: thread not found"
