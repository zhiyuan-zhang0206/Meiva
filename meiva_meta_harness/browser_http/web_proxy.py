"""Same-origin front door: stream non-backend requests to the local web upstream.

When `web_upstream_port` is configured, the Agent Host browser port becomes the single
origin. Backend namespaces stay local (an unknown path inside them is a plain 404, never
proxied); every other path is streamed to the web server on loopback. An unreachable
upstream yields a clean 503 and never touches the local backend routes.

The web server rewrites `/api` back to the local entry, which asks for no login. A public entry
therefore proxies no path that any reading could turn into a backend one, and marks what it does
proxy so that the local entry refuses it should the web server send it back.
"""

import re
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from urllib.parse import unquote

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import PlainTextResponse
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse

from meiva_meta_harness.browser_http.contracts.routes import (
    LOCAL_PREFIXES,
    WEB_PROXY,
    WEB_PROXY_METHODS,
)

_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
_CONNECT_TIMEOUT_S = 2.0
# An `X-Forwarded-*` name that `local_request_origin` does not know, so it is never local.
_PUBLIC_ENTRY_MARK = ("x-forwarded-meiva-entry", "public")
_BACKEND_NAMES = frozenset(prefix.removeprefix("/") for prefix in LOCAL_PREFIXES)


def is_local_path(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in LOCAL_PREFIXES)


# meiva:note
# Deliberately wider than any one server's path rules: decode until nothing changes, then refuse a
# backend name in any segment, however the segments are separated or cased.
def _may_reach_backend(path: str) -> bool:
    while (decoded := unquote(path)) != path:
        path = decoded
    return any(part.strip().lower() in _BACKEND_NAMES for part in re.split(r"[/\\?#;]", path))


def _unavailable() -> Response:
    return PlainTextResponse(
        "Web upstream unavailable", status_code=503, headers={"Cache-Control": "no-store"}
    )


def install_web_proxy(app: FastAPI, upstream_port: int, *, public: bool) -> None:
    """Register the catch-all proxy; call after every local route is included."""
    # One pooled client for every request: a page load fans out into dozens of asset fetches.
    client = httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{upstream_port}",
        timeout=httpx.Timeout(None, connect=_CONNECT_TIMEOUT_S),
        limits=httpx.Limits(max_connections=128, max_keepalive_connections=32),
        follow_redirects=False,
        trust_env=False,
    )
    app_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(scope: FastAPI) -> AsyncGenerator[None]:
        try:
            async with app_lifespan(scope):
                yield
        finally:
            await client.aclose()

    app.router.lifespan_context = lifespan

    async def _body(request: Request) -> AsyncIterator[bytes]:
        async for chunk in request.stream():
            yield chunk

    @app.api_route(WEB_PROXY, methods=list(WEB_PROXY_METHODS), include_in_schema=False)
    async def web_proxy(path: str, request: Request) -> Response:
        if (_may_reach_backend if public else is_local_path)(f"/{path}"):
            return PlainTextResponse("Not Found", status_code=404)
        # The web server names this `Host` to the backend when it rewrites `/api` back here, and
        # that decides whether the request needs a login. Never let the client library supply one.
        if len(request.headers.getlist("host")) != 1:
            return PlainTextResponse("Bad Request", status_code=400)
        headers = [
            (name, value) for name, value in request.headers.items() if name not in _HOP_BY_HOP
        ]
        if public:
            headers.append(_PUBLIC_ENTRY_MARK)
        target = request.url.path
        if request.url.query:
            target = f"{target}?{request.url.query}"
        upstream = await _send(client, request, headers, target, _body)
        if upstream is None:
            return _unavailable()
        response = StreamingResponse(
            _raw(upstream),
            status_code=upstream.status_code,
            background=BackgroundTask(upstream.aclose),
        )
        response.raw_headers = [
            (name.encode("latin-1"), value.encode("latin-1"))
            for name, value in upstream.headers.multi_items()
            if name.lower() not in _HOP_BY_HOP
        ]
        return response


# A pooled keep-alive connection can be dead after an upstream restart; for requests that are safe
# to repeat the first such failure is retried once on a fresh connection.
_STALE_CONNECTION = (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)


async def _send(
    client: httpx.AsyncClient,
    request: Request,
    headers: list[tuple[str, str]],
    target: str,
    body: Callable[[Request], AsyncIterator[bytes]],
) -> httpx.Response | None:
    repeatable = request.method in {"GET", "HEAD"}
    for attempt in range(2 if repeatable else 1):
        upstream_request = client.build_request(
            request.method,
            target,
            headers=headers,
            content=None if repeatable else body(request),
        )
        try:
            return await client.send(upstream_request, stream=True)
        except _STALE_CONNECTION:
            if attempt == 0 and repeatable:
                continue
            return None
        except httpx.HTTPError:
            return None
    return None


async def _raw(upstream: httpx.Response) -> AsyncIterator[bytes]:
    try:
        async for chunk in upstream.aiter_raw():
            yield chunk
    except httpx.HTTPError:
        return
