"""Same-origin front door: stream non-backend requests to the local web upstream.

When `web_upstream_port` is configured, the Agent Host browser port becomes the single
origin. Backend namespaces stay local (an unknown path inside them is a plain 404, never
proxied); every other path is streamed to the web server on loopback. An unreachable
upstream yields a clean 503 and never touches the local backend routes.
"""

from collections.abc import AsyncIterator

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import PlainTextResponse
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse

LOCAL_PREFIXES = ("/api", "/mcp", "/healthz", "/oauth", "/.well-known")
_PROXY_METHODS = ["GET", "HEAD", "POST"]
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


def is_local_path(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in LOCAL_PREFIXES)


def _unavailable() -> Response:
    return PlainTextResponse(
        "Web upstream unavailable", status_code=503, headers={"Cache-Control": "no-store"}
    )


def install_web_proxy(app: FastAPI, upstream_port: int) -> None:
    """Register the catch-all proxy; call after every local route is included."""
    base_url = f"http://127.0.0.1:{upstream_port}"
    timeout = httpx.Timeout(None, connect=_CONNECT_TIMEOUT_S)

    async def _body(request: Request) -> AsyncIterator[bytes]:
        async for chunk in request.stream():
            yield chunk

    @app.api_route("/{path:path}", methods=_PROXY_METHODS, include_in_schema=False)
    async def web_proxy(path: str, request: Request) -> Response:
        if is_local_path(f"/{path}"):
            return PlainTextResponse("Not Found", status_code=404)
        headers = [
            (name, value) for name, value in request.headers.items() if name not in _HOP_BY_HOP
        ]
        target = request.url.path
        if request.url.query:
            target = f"{target}?{request.url.query}"
        client = httpx.AsyncClient(
            base_url=base_url, timeout=timeout, follow_redirects=False, trust_env=False
        )
        try:
            upstream = await client.send(
                client.build_request(
                    request.method,
                    target,
                    headers=headers,
                    content=_body(request) if request.method == "POST" else None,
                ),
                stream=True,
            )
        except httpx.HTTPError:
            await client.aclose()
            return _unavailable()

        async def close() -> None:
            await upstream.aclose()
            await client.aclose()

        response = StreamingResponse(
            _raw(upstream), status_code=upstream.status_code, background=BackgroundTask(close)
        )
        response.raw_headers = [
            (name.encode("latin-1"), value.encode("latin-1"))
            for name, value in upstream.headers.multi_items()
            if name.lower() not in _HOP_BY_HOP
        ]
        return response


async def _raw(upstream: httpx.Response) -> AsyncIterator[bytes]:
    try:
        async for chunk in upstream.aiter_raw():
            yield chunk
    except httpx.HTTPError:
        return
