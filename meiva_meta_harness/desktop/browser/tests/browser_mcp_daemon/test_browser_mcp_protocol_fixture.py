# meiva:note
# The Rust desktop external-link opener sends the `new_page` request; this owner test keeps the
# checked-in fixture valid against the daemon's real line parser and the protocol types.
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import cast

import pytest
from mcp import types
from pydantic import BaseModel, TypeAdapter

from meiva_meta_harness.desktop.browser.protocol import WIRE_REQUEST, Response
from meiva_meta_harness.desktop.browser.wire_server import WireBrowser, serve_line

_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "browser_mcp_protocol.json"
_RESPONSE: TypeAdapter[Response] = TypeAdapter(Response)


def build_fixture() -> dict[str, object]:
    return {
        "new_page_request": {
            "id": 1,
            "method": "call_tool",
            "tool": "new_page",
            "args": {"url": "https://example.com/path?x=1"},
        },
        "valid_requests": [
            {"name": "ping", "request": {"id": 0, "method": "ping"}},
            {"name": "list_tools", "request": {"id": 1, "method": "list_tools"}},
            {
                "name": "call_tool",
                "request": {
                    "id": 2,
                    "method": "call_tool",
                    "tool": "new_page",
                    "args": {"url": "https://example.com/"},
                },
            },
            {
                "name": "call_tool_with_agent",
                "request": {
                    "id": 3,
                    "method": "call_tool",
                    "tool": "new_page",
                    "args": {"url": "https://example.com/"},
                    "agent_id": 7,
                },
            },
        ],
        "responses": [
            {"name": "ok_null_result", "response": {"id": 1, "ok": True, "result": None}},
            {
                "name": "ok_tool_result",
                "response": {
                    "id": 1,
                    "ok": True,
                    "result": {"content": [], "isError": False},
                },
            },
            {
                "name": "error",
                "response": {"id": 1, "ok": False, "error": "Unknown method: nope"},
            },
        ],
    }


def render_fixture() -> str:
    return json.dumps(build_fixture(), indent=2) + "\n"


class _RequestCase(BaseModel):
    name: str
    request: dict[str, object]


class _ResponseCase(BaseModel):
    name: str
    response: dict[str, object]


class _ProtocolFixture(BaseModel):
    new_page_request: dict[str, object]
    valid_requests: list[_RequestCase]
    responses: list[_ResponseCase]


def _load_fixture() -> _ProtocolFixture:
    return _ProtocolFixture.model_validate_json(_FIXTURE.read_text(encoding="utf-8"))


_RESPONSES = _load_fixture().responses


def _request_id(request: dict[str, object]) -> int:
    value = request.get("id")
    assert isinstance(value, int) and not isinstance(value, bool)
    return value


def _new_page_url(request: dict[str, object]) -> str:
    args = request.get("args")
    assert isinstance(args, dict)
    value = cast(dict[str, object], args).get("url")
    assert isinstance(value, str)
    return value


def test_the_shared_fixture_is_fresh_from_the_protocol_case_table() -> None:
    assert _FIXTURE.read_text(encoding="utf-8") == render_fixture()


def test_valid_request_cases_parse_through_the_daemon_parser() -> None:
    fixture = _load_fixture()
    requests = [case.request for case in fixture.valid_requests]
    requests.append(fixture.new_page_request)
    for request in requests:
        parsed = WIRE_REQUEST.validate_json(json.dumps(request))
        assert parsed.get("id") == request.get("id")


@pytest.mark.parametrize(
    "case",
    _RESPONSES,
    ids=[case.name for case in _RESPONSES],
)
def test_response_cases_match_the_protocol_response_union(case: _ResponseCase) -> None:
    parsed = _RESPONSE.validate_python(case.response)
    if case.response.get("ok") is True:
        assert parsed["ok"] is True
    else:
        assert parsed["ok"] is False


class _Writer:
    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, raw: bytes) -> None:
        self.data.extend(raw)

    async def drain(self) -> None:
        return None


class _Daemon:
    def __init__(self, expected_url: str) -> None:
        self.dead = asyncio.Event()
        self.staging = None
        self.expected_url = expected_url
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def call_tool(
        self, name: str, args: dict[str, object], current_page: int | None
    ) -> tuple[types.CallToolResult, int | None]:
        self.calls.append((name, dict(args)))
        assert name == "new_page"
        assert args == {"url": self.expected_url}
        assert current_page is None
        return types.CallToolResult(content=[], is_error=False), 1


def test_the_rust_new_page_request_round_trips_through_the_real_line_server() -> None:
    request = _load_fixture().new_page_request
    url = _new_page_url(request)
    daemon = _Daemon(url)
    writer = _Writer()
    line = (json.dumps(request) + "\n").encode()
    _ = asyncio.run(
        serve_line(
            line,
            cast(asyncio.StreamWriter, writer),
            cast(WireBrowser, daemon),
            None,
        )
    )
    reply = _RESPONSE.validate_json(bytes(writer.data))
    assert reply["id"] == _request_id(request)
    assert reply["ok"] is True
    assert daemon.calls == [("new_page", {"url": url})]
