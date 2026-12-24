import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from typing import cast
from uuid import UUID

import httpx
from fastapi import Response
from starlette.types import Message

from meiva_meta_harness.browser_http.app import build_browser_fastapi_app, with_release_header
from meiva_meta_harness.browser_http.tests.door_fakes import signed_in_web

_BEARER = "test-browser-deploy-bearer"
_COMMIT = "a" * 40
_ATTACH = b'event: snapshot_invalidated\ndata: {"kind":"snapshot_invalidated","version":0}\n\n'


async def test_api_responses_identify_the_serving_release(tmp_path: Path) -> None:
    async def call_host(action: str, _payload: dict[str, object]) -> Response:
        if action == "roster":
            return Response(b"[]", media_type="application/json")
        raise RuntimeError("unexpected error")

    app = with_release_header(
        build_browser_fastapi_app(
            call_host,
            gateway_token_digest=sha256(_BEARER.encode()).hexdigest(),
            monotonic=lambda: 0.0,
            wall_clock=lambda: 0.0,
            mint_session=lambda: "unused",
            session_db_path=tmp_path / "sessions.sqlite3",
            commit_sha=_COMMIT,
            admit=signed_in_web(),
        ),
        f"rel-{_COMMIT}",
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"Authorization": f"Bearer {_BEARER}"}
        for path, auth, status in (
            ("/api/agents", headers, 200),
            ("/api/agents", {}, 401),
            ("/api/unavailable", {}, 404),
            ("/api/chat/live/agents/stream?focus=x", headers, 422),
            ("/api/agents/create-options", headers, 500),
        ):
            response = await client.get(path, headers=auth)
            assert response.status_code == status
            assert response.headers["X-Meiva-Release"] == f"rel-{_COMMIT}"
        assert "X-Meiva-Release" not in (await client.get("/healthz")).headers


async def test_quiesce_closes_the_chat_stream_while_a_read_is_pending(tmp_path: Path) -> None:
    updating, reading, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    sent: list[bytes] = []

    async def call_host(_action: str, _payload: dict[str, object]) -> Response:
        raise AssertionError("The stream must use its own port")

    @asynccontextmanager
    async def open_conversation(
        _agent: UUID | int,
        _after_rev: int | None = None,
        _hint: str | None = None,
        _watch: object = (),
    ) -> AsyncGenerator[AsyncIterator[bytes]]:
        async def frames() -> AsyncIterator[bytes]:
            yield _ATTACH
            reading.set()
            await asyncio.Future[None]()

        try:
            yield frames()
        finally:
            closed.set()

    app = with_release_header(
        build_browser_fastapi_app(
            call_host,
            gateway_token_digest=sha256(_BEARER.encode()).hexdigest(),
            monotonic=lambda: 0.0,
            wall_clock=lambda: 0.0,
            mint_session=lambda: "unused",
            session_db_path=tmp_path / "sessions.sqlite3",
            commit_sha=_COMMIT,
            updating=updating,
            open_conversation=open_conversation,
            admit=signed_in_web(),
        ),
        f"rel-{_COMMIT}",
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
        assert sent == [_ATTACH]
        _ = updating.set()
    assert sent == [_ATTACH, b""]
    assert closed.is_set()
