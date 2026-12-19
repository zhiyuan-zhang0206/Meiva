import asyncio
from hashlib import sha256
from typing import cast

import httpx
from fastapi import HTTPException, Response
from starlette.types import Message

from services.agent_runner.browser_http.app import create_browser_app

_BEARER = "test-browser-deploy-bearer"
_COMMIT = "a" * 40
_CURSOR = "0" * 32 + ":0"


async def test_api_responses_identify_the_serving_release() -> None:
    async def call_host(action: str, _payload: dict[str, object]) -> Response:
        if action == "roster":
            return Response(b"[]", media_type="application/json")
        raise RuntimeError("unexpected error")

    app = create_browser_app(
        call_host,
        gateway_token_digest=sha256(_BEARER.encode()).hexdigest(),
        monotonic=lambda: 0.0,
        wall_clock=lambda: 0.0,
        mint_session=lambda: "unused",
        commit_sha=_COMMIT,
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"Authorization": f"Bearer {_BEARER}"}
        for path, auth, status in (
            ("/api/agents", headers, 200),
            ("/api/agents", {}, 401),
            ("/api/unavailable", {}, 404),
            ("/api/chat/live/agents?focus=x", headers, 422),
            ("/api/chat/live/agents", headers, 500),
        ):
            response = await client.get(path, headers=auth)
            assert response.status_code == status
            assert response.headers["X-Meiva-Release"] == f"rel-{_COMMIT}"
        assert "X-Meiva-Release" not in (await client.get("/healthz")).headers


async def test_open_chat_stream_announces_while_a_read_is_pending() -> None:
    updating, reading, notice = asyncio.Event(), asyncio.Event(), asyncio.Event()
    sent: list[bytes] = []
    calls = 0

    async def call_host(_action: str, _payload: dict[str, object]) -> Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return Response(f'{{"cursor":"{_CURSOR}","reset":true}}', media_type="application/json")
        if calls == 2:
            reading.set()
            await asyncio.Future[None]()
        if calls == 3:
            assert notice.is_set()
            return Response(f'{{"cursor":"{_CURSOR}"}}', media_type="application/json")
        raise HTTPException(503)

    app = create_browser_app(
        call_host,
        gateway_token_digest=sha256(_BEARER.encode()).hexdigest(),
        monotonic=lambda: 0.0,
        wall_clock=lambda: 0.0,
        mint_session=lambda: "unused",
        commit_sha=_COMMIT,
        updating=updating,
    )

    async def receive() -> Message:
        # StreamingResponse's disconnect watcher can wait until the test completes.
        await asyncio.Future[None]()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            assert (b"x-meiva-release", f"rel-{_COMMIT}".encode()) in message["headers"]
        if message["type"] == "http.response.body":
            body = cast(bytes, message["body"])
            sent.append(body)
            if body == b": updating\n\n":
                notice.set()

    async def stream() -> None:
        path = "/api/agents/123/stream"
        await app(
            {
                "type": "http",
                "asgi": {"spec_version": "2.4"},
                "method": "GET",
                "scheme": "http",
                "path": path,
                "raw_path": path.encode(),
                "query_string": b"",
                "headers": [(b"authorization", f"Bearer {_BEARER}".encode())],
            },
            receive,
            send,
        )

    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(stream())
        _ = await reading.wait()
        assert sent == [b"event: reset\ndata: {}\n\n"]
        _ = updating.set()
    assert sent == [b"event: reset\ndata: {}\n\n", b": updating\n\n", b": keepalive\n\n", b""]
