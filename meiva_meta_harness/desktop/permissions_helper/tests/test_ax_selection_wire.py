from __future__ import annotations

import json
import socket
import tempfile
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TypedDict

import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_meta_harness.host.permissions_helper import client
from meiva_meta_harness.host.permissions_helper.client import PermissionsHelperClient


class _AxActOptions(TypedDict, total=False):
    pid: int
    value: str
    native_action: str
    text: str
    prefix: str
    suffix: str
    selection_type: str
    timeout_ms: int


def roundtrip(
    call: Callable[[PermissionsHelperClient], Mapping[str, object]],
    response: dict[str, object],
) -> tuple[dict[str, object], Mapping[str, object]]:
    requests: list[dict[str, object]] = []
    with tempfile.TemporaryDirectory(prefix="meiva-ax-wire-", dir="/tmp") as directory:
        path = Path(directory) / "helper.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            listener.listen(1)
            listener.settimeout(3)

            def serve() -> None:
                with listener.accept()[0] as connection, connection.makefile("rb") as stream:
                    request = object_of(json.loads, stream.readline())
                    assert is_object_dict(request)
                    requests.append(request)
                    connection.sendall(json.dumps(response).encode() + b"\n")

            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            try:
                result = call(PermissionsHelperClient(path))
            finally:
                worker.join(timeout=3)
                assert not worker.is_alive(), "test helper server did not finish"
    assert len(requests) == 1
    return requests[0], result


@pytest.mark.parametrize(
    ("action", "options", "expected"),
    [
        ("press", {}, {}),
        (
            "perform_action",
            {"native_action": "AXCustomApplicationAction"},
            {"native_action": "AXCustomApplicationAction"},
        ),
        (
            "select_text",
            {
                "text": "\U0001f600needle",
                "prefix": "",
                "suffix": "!",
                "selection_type": "cursor_after",
            },
            {
                "text": "\U0001f600needle",
                "prefix": "",
                "suffix": "!",
                "selection_type": "cursor_after",
            },
        ),
        ("select_text", {"text": "needle"}, {"text": "needle"}),
    ],
)
def test_ax_extended_request_roundtrip_omits_absent_fields(
    action: str, options: _AxActOptions, expected: dict[str, object]
) -> None:
    request, result = roundtrip(
        lambda c: c.ax_act("Mail", 7, action, **options),
        {"ok": True, "result": {"completed": True}},
    )
    assert request == {
        "method": "ax_act",
        "app": "Mail",
        "id": 7,
        "action": action,
        "timeout_ms": 2000,
        **expected,
    }
    assert result == {"completed": True}
    assert "text" not in result and "prefix" not in result and "suffix" not in result


def test_ax_extended_helper_failure_surfaces_without_echoing_selection_payload() -> None:
    with pytest.raises(client.PermissionsHelperError, match="text selection is ambiguous") as error:
        roundtrip(
            lambda c: c.ax_act(
                "Mail", 7, "select_text", text="private-needle", prefix="private-context"
            ),
            {"ok": False, "error": "text selection is ambiguous; add prefix or suffix"},
        )
    assert "private-needle" not in str(error.value) and "private-context" not in str(error.value)


@pytest.mark.parametrize("target", [{"pid": 9001}, {"bundle_id": "test.editor"}])
def test_explicit_tree_target_crosses_socket_without_an_app_name(target: dict[str, object]) -> None:
    request, _ = roundtrip(
        lambda c: c.ax_tree(target=target),
        {"ok": True, "result": {}},
    )
    assert "app" not in request and "target" not in request
    assert {key: request[key] for key in target} == target


def test_action_pid_crosses_socket_with_observed_display_metadata() -> None:
    request, _ = roundtrip(
        lambda c: c.ax_act("Mail", 7, "press", pid=9001),
        {"ok": True, "result": {}},
    )
    assert request["app"] == "Mail" and request["pid"] == 9001
