"""The browser's move route hands the Host's move command the request and streams its reply."""

from collections.abc import AsyncIterator
from hashlib import sha256
from pathlib import Path

import httpx
from fastapi import Response
from pydantic import JsonValue, TypeAdapter

from base.daemon.http_transport import IteratorBody, RouteAnswer
from meiva_meta_harness.browser_http.app import build_browser_fastapi_app

_BEARER = "node-fixture-browser-bearer-move"
_UUID = "0190a000-0000-7000-8000-00000000f00d"
_REQUEST: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])


async def test_a_signed_in_move_reaches_the_host_command_and_streams_back(tmp_path: Path) -> None:
    asked: list[dict[str, JsonValue]] = []

    async def command(raw: bytes) -> RouteAnswer:
        asked.append(_REQUEST.validate_json(raw))

        async def lines() -> AsyncIterator[bytes]:
            yield b'{"done":true}\n'

        async def close() -> None:
            return None

        return 200, IteratorBody(lines(), close), "application/x-ndjson"

    async def call_host(_action: str, _payload: dict[str, object]) -> Response:
        raise AssertionError("a move is not a user call")

    app = build_browser_fastapi_app(
        call_host,
        gateway_token_digest=sha256(_BEARER.encode()).hexdigest(),
        monotonic=lambda: 0.0,
        wall_clock=lambda: 0.0,
        mint_session=lambda: "unused",
        session_db_path=tmp_path / "sessions.sqlite3",
        move_command=command,
    )
    body = {"to": "beta", "message": "why"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        unsigned = await client.post(f"/api/agents/{_UUID}/move", json=body)
        response = await client.post(
            f"/api/agents/{_UUID}/move", json=body, headers={"Authorization": f"Bearer {_BEARER}"}
        )

    assert unsigned.status_code == 401
    assert response.content == b'{"done":true}\n'
    assert asked == [{"agent": _UUID, "cancel": False, **body}]
