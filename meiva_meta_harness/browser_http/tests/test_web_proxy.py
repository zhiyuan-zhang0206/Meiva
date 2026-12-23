import asyncio
import random
from collections.abc import AsyncIterator
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request, Response

from base.host.env.tests import port_lease
from meiva_meta_harness.browser_http.server import BrowserListenerConfig, build_browser_listener
from meiva_meta_harness.browser_http.web_proxy import install_web_proxy, is_local_path


def _free_port() -> int:
    return port_lease.lease_ports(1, rng=random.SystemRandom())[0]


def _upstream() -> FastAPI:
    app = FastAPI()

    @app.api_route("/{path:path}", methods=["GET", "HEAD", "POST"])
    async def echo(path: str, request: Request) -> Response:
        response = Response(
            f"{request.method} /{path}?{request.url.query}|{(await request.body()).decode()}"
            f"|cookie={request.headers.get('cookie')}|host={request.headers.get('host')}",
            status_code=201 if path == "created" else 200,
            headers={"Content-Security-Policy": "default-src 'self'"},
        )
        response.set_cookie("a", "1")
        response.set_cookie("b", "2")
        return response

    return app


def _front(upstream_port: int) -> FastAPI:
    app = FastAPI()

    @app.get("/api/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/healthz")
    async def healthz() -> dict[str, bool]:
        return {"ok": True}

    install_web_proxy(app, upstream_port, public=False)
    return app


async def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://front")


async def _serve(app: FastAPI, port: int) -> AsyncIterator[None]:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        yield
    finally:
        server.should_exit = True
        await task


@pytest.mark.parametrize(
    ("path", "local"),
    [
        ("/api/x", True),
        ("/api", True),
        ("/mcp", True),
        ("/mcp/sse", True),
        ("/healthz", True),
        ("/oauth/token", True),
        ("/.well-known/oauth-authorization-server", True),
        ("/", False),
        ("/login", False),
        ("/_next/static/a.js", False),
        ("/apiary", False),
        ("/mcpx", False),
    ],
)
def test_local_path_classification(path: str, local: bool) -> None:
    assert is_local_path(path) is local


async def test_frontend_requests_stream_through_with_headers_and_cookies() -> None:
    port = _free_port()
    async for _ in _serve(_upstream(), port):
        async with await _client(_front(port)) as client:
            got = await client.get("/login?next=%2F", headers={"Cookie": "s=1"})
            assert got.status_code == 200
            # The web server names this `Host` when it rewrites back to the listener.
            assert got.text == "GET /login?next=%2F||cookie=s=1|host=front"
            assert got.headers["content-security-policy"] == "default-src 'self'"
            assert len(got.headers.get_list("set-cookie")) == 2
            # The frontend serves pages and assets only: a write method never reaches it.
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                assert (await client.request(method, "/created")).status_code == 405
            head = await client.head("/")
            assert head.status_code == 200 and head.content == b""


async def test_a_request_without_one_host_never_reaches_the_web_server() -> None:
    async with await _client(_front(_free_port())) as client:
        assert (await client.get("/", headers=[("Host", "a"), ("Host", "b")])).status_code == 400


async def test_local_routes_win_and_unknown_backend_paths_are_not_proxied() -> None:
    port = _free_port()
    async for _ in _serve(_upstream(), port):
        async with await _client(_front(port)) as client:
            assert (await client.get("/api/ping")).json() == {"ok": True}
            assert (await client.get("/healthz")).json() == {"ok": True}
            assert (await client.get("/api/unknown")).status_code == 404
            assert (await client.get("/mcp")).status_code == 404


async def test_unreachable_upstream_is_503_and_backend_stays_available() -> None:
    async with await _client(_front(_free_port())) as client:
        down = await client.get("/")
        assert down.status_code == 503
        assert (await client.get("/api/ping")).status_code == 200
        assert (await client.get("/healthz")).status_code == 200


def test_listener_config_validates_the_optional_web_upstream_port(tmp_path: Path) -> None:
    def build(upstream: int | None) -> BrowserListenerConfig:
        return build_browser_listener(
            host="127.0.0.1",
            port=18280,
            token_digest=sha256(b"fixture").hexdigest(),
            mint_session=lambda: "s",
            session_db_path=tmp_path / "sessions.sqlite3",
            web_upstream_port=upstream,
        )

    assert build(None).web_upstream_port is None
    assert build(18290).web_upstream_port == 18290
    for bad in (0, 70000, 18280):
        with pytest.raises(ValueError):
            _ = build(bad)


def _asset_upstream(client_ports: set[int]) -> FastAPI:
    app = FastAPI()

    @app.get("/_next/static/{name}")
    async def asset(name: str, request: Request) -> Response:
        client_ports.add(request.client.port if request.client else 0)
        await asyncio.sleep(0.02)
        return Response(name.encode() * 50_000, media_type="application/javascript")

    return app


async def test_pooled_proxy_streams_concurrent_assets_over_real_sockets() -> None:
    upstream_port, front_port = _free_port(), _free_port()
    ports: set[int] = set()
    async for _ in _serve(_asset_upstream(ports), upstream_port):
        async for _ in _serve(_front(upstream_port), front_port):
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{front_port}") as client:
                for _round in range(3):
                    replies = await asyncio.gather(
                        *(client.get(f"/_next/static/c{i}.js") for i in range(40))
                    )
                    assert [len(r.content) for r in replies] == [
                        len(f"c{i}.js") * 50_000 for i in range(40)
                    ]
                assert (await client.get("/api/ping")).json() == {"ok": True}
    # Three rounds of 40 requests share the pool instead of opening a socket per request.
    assert len(ports) <= 64


async def test_proxy_answers_503_while_upstream_is_down_and_recovers_after_restart() -> None:
    upstream_port, front_port = _free_port(), _free_port()
    async for _ in _serve(_front(upstream_port), front_port):
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{front_port}") as client:
            assert (await client.get("/_next/static/a.js")).status_code == 503
            assert (await client.get("/api/ping")).status_code == 200
            async for _ in _serve(_asset_upstream(set()), upstream_port):
                assert (await client.get("/_next/static/a.js")).status_code == 200
                assert (await client.get("/_next/static/b.js")).status_code == 200
            # The upstream restarted: the pooled keep-alive socket is dead, the next call must heal.
            assert (await client.get("/_next/static/a.js")).status_code == 503
            assert (await client.get("/healthz")).status_code == 200
            async for _ in _serve(_asset_upstream(set()), upstream_port):
                assert (await client.get("/_next/static/a.js")).status_code == 200
