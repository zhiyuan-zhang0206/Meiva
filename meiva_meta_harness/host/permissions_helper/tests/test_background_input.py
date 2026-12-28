import json
import socketserver
import tempfile
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_meta_harness.host.permissions_helper.client import (
    BackgroundRefusedError,
    PermissionsHelperClient,
    PermissionsHelperError,
    UserAbortError,
    parse_reply,
)

TARGET: dict[str, object] = {"frontmost_changed": False, "pid": 7, "window_id": 42}
RESULTS: dict[str, dict[str, object]] = {
    "bg_click": {"pressed": True, "role": "AXButton", "label": "Save", **TARGET},
    "bg_type": {"posted": 6, **TARGET},
    "bg_key": {"posted_key": 36, "modifiers": ["shift"], **TARGET},
}
CALLS: dict[str, Callable[[PermissionsHelperClient], object]] = {
    "bg_click": lambda helper: helper.bg_click(7, 42, 10.5, 20),
    "bg_type": lambda helper: helper.bg_type(7, 42, "s3cret"),
    "bg_key": lambda helper: helper.bg_key(7, 42, 36, modifiers=["shift"]),
}


# meiva:note
# A helper on a real socket: it records each request and answers `ping` with `ping`, and any other
# method with `refusal` when there is one, else with its row of `RESULTS`.
class Helper:
    def __init__(self, path: str) -> None:
        self.ping: dict[str, object] = {"bg_input_v1": True}
        self.refusal: dict[str, object] | None = None
        self.requests: list[dict[str, object]] = []
        self.client = PermissionsHelperClient(path)

    def reply(self, line: bytes) -> dict[str, object]:
        request = object_of(json.loads, line)
        assert is_object_dict(request)
        self.requests.append(dict(request))
        method = str(request["method"])
        if method == "ping":
            return {"id": 1, "ok": True, "result": self.ping}
        return self.refusal or {"id": 1, "ok": True, "result": RESULTS[method]}


@pytest.fixture
def helper() -> Iterator[Helper]:
    # A Unix socket path holds about 100 characters, fewer than pytest's tmp_path takes on macOS.
    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        path = str(Path(root) / "helper.sock")
        fake = Helper(path)

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                reply = fake.reply(self.rfile.readline())
                _ = self.wfile.write(json.dumps(reply).encode() + b"\n")

        with socketserver.UnixStreamServer(path, Handler) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.01,))
            thread.start()
            yield fake
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("method", CALLS)
def test_each_call_checks_the_capability_then_sends_its_fields(helper: Helper, method: str) -> None:
    sent = {
        "bg_click": {"x": 10.5, "y": 20},
        "bg_type": {"text": "s3cret"},
        "bg_key": {"key": 36, "modifiers": ["shift"]},
    }
    assert CALLS[method](helper.client) == RESULTS[method]
    assert helper.requests == [
        {"id": 1, "method": "ping"},
        {"id": 1, "method": method, "pid": 7, "window_id": 42, **sent[method]},
    ]


def test_optional_fields_are_sent_only_when_given(helper: Helper) -> None:
    _ = helper.client.bg_click(
        7, 42, 1, 2, expected_width=800, expected_height=600, size_tolerance=1.5
    )
    assert helper.requests[-1] == {
        "id": 1,
        "method": "bg_click",
        "pid": 7,
        "window_id": 42,
        "x": 1,
        "y": 2,
        "expected_width": 800,
        "expected_height": 600,
        "size_tolerance": 1.5,
    }
    _ = helper.client.bg_key(7, 42, 53)
    assert "modifiers" not in helper.requests[-1]


@pytest.mark.parametrize("method", CALLS)
@pytest.mark.parametrize("ping", [{}, {"bg_input_v1": False}])
def test_a_helper_without_the_capability_is_refused_and_sent_nothing(
    helper: Helper, method: str, ping: dict[str, object]
) -> None:
    helper.ping = ping
    with pytest.raises(PermissionsHelperError, match="lacks bg_input_v1") as raised:
        _ = CALLS[method](helper.client)
    assert not isinstance(raised.value, BackgroundRefusedError)
    assert "s3cret" not in str(raised.value)
    # No foreground method is tried instead.
    assert [request["method"] for request in helper.requests] == ["ping"]


@pytest.mark.parametrize("method", CALLS)
def test_a_refusal_raises_its_own_error_and_is_not_retried(helper: Helper, method: str) -> None:
    message = "background_refused/window_gone: call list_windows again"
    helper.refusal = {"id": 1, "ok": False, "error": message, "error_code": "background_refused"}
    with pytest.raises(BackgroundRefusedError) as raised:
        _ = CALLS[method](helper.client)
    assert str(raised.value) == message
    assert isinstance(raised.value, PermissionsHelperError)
    assert [request["method"] for request in helper.requests] == ["ping", method]


def test_only_the_refusal_code_means_that_nothing_happened() -> None:
    def failure(**fields: object) -> bytes:
        return json.dumps({"id": 1, "ok": False, **fields}).encode() + b"\n"

    # The press was attempted: the code is absent, whatever the text says.
    with pytest.raises(PermissionsHelperError) as attempted:
        _ = parse_reply(failure(error="background_refused/x: AXError -25206"), "bg_click")
    assert type(attempted.value) is PermissionsHelperError
    with pytest.raises(UserAbortError):
        _ = parse_reply(failure(error="stopped", error_code="user_abort"), "bg_click")
