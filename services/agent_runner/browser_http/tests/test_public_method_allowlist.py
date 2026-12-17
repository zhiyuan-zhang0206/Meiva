"""The single-origin front door rejects every method the retired httpd routers rejected.

The public tunnels used to reach the host through httpd allowlists that filtered by method as well
as by path. cloudflared path rules reproduce the path half; this test pins the method half on the
host itself: for each allowlisted path, every method the httpd answered with 404/405 is answered
with 404/405 here too, by routing alone, before any handler asks the host.
"""

import socket
from hashlib import sha256
from typing import cast

import httpx
import pytest
from fastapi import Response

from services.agent_runner.browser_http.app import create_browser_app

_BEARER = "node-fixture-browser-bearer-method-allowlist"
_AGENT = "0190a000-0000-7000-8000-00000000f00d"
_ATTACHMENT = "00000000-0000-4000-9000-00000000f019"
_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")

# (path, methods the httpd routers forwarded); every other method was a 404 or 405 there.
_ALLOWLIST: tuple[tuple[str, frozenset[str]], ...] = (
    ("/api/schedules/start", frozenset({"POST"})),
    ("/api/attention/focus", frozenset({"POST"})),
    ("/api/auth/login", frozenset({"POST"})),
    ("/api/auth/logout", frozenset({"POST"})),
    ("/api/auth/check", frozenset({"GET"})),
    (f"/api/agents/{_AGENT}/inbox?generation=0", frozenset({"POST"})),
    (f"/api/agents/{_AGENT}/turns/1/cancel?generation=0", frozenset({"POST"})),
    (f"/api/agents/{_AGENT}/questions/answers?generation=0", frozenset({"POST"})),
    (f"/api/agents/{_AGENT}/view?generation=0", frozenset({"POST"})),
    (f"/api/agents/{_AGENT}/attachments/{_ATTACHMENT}/parts?generation=0", frozenset({"POST"})),
    (f"/api/agents/{_AGENT}/attachments/{_ATTACHMENT}/discard?generation=0", frozenset({"POST"})),
    ("/api/agents", frozenset({"GET"})),
    ("/api/agents/aliases/7", frozenset({"GET"})),
    (f"/api/agents/{_AGENT}/history", frozenset({"GET"})),
    ("/api/commands", frozenset({"GET"})),
    (f"/api/agents/{_AGENT}/commands", frozenset({"GET"})),
    (f"/api/agents/{_AGENT}/steps", frozenset({"GET"})),
    ("/api/schedules", frozenset({"GET"})),
    ("/api/schedules/runs", frozenset({"GET"})),
    ("/api/chat/live/agents", frozenset({"GET"})),
    ("/api/status/live", frozenset({"GET"})),
    ("/api/status/usage", frozenset({"GET"})),
    ("/api/status/balances", frozenset({"GET"})),
    (f"/api/agents/{_AGENT}/questions?generation=0", frozenset({"GET"})),
    (f"/api/agents/{_AGENT}/files/list?generation=0", frozenset({"GET"})),
    (f"/api/agents/{_AGENT}/attachments/{_ATTACHMENT}?generation=0", frozenset({"GET"})),
    (f"/api/agents/{_AGENT}/stream?generation=0", frozenset({"GET"})),
    (f"/api/agents/{_AGENT}/timeline?generation=0", frozenset({"GET"})),
    (f"/api/agents/{_AGENT}/activity?generation=0", frozenset({"GET"})),
    (f"/api/agents/{_AGENT}/workspace/to-user?generation=0", frozenset({"GET"})),
    ("/", frozenset({"GET", "HEAD"})),
    ("/node", frozenset({"GET", "HEAD"})),
    ("/login", frozenset({"GET", "HEAD"})),
    ("/control", frozenset({"GET", "HEAD"})),
    ("/icon.svg", frozenset({"GET", "HEAD"})),
    ("/_next/static/chunks/a.js", frozenset({"GET", "HEAD"})),
)

_REJECTED = [
    (method, path)
    for path, allowed in _ALLOWLIST
    for method in _METHODS
    if method not in allowed
    # HEAD on a GET route is GET without a body: same handler, same authentication, no new
    # surface. The httpd answered it 405 on /api; the host answering it like GET is accepted.
    and not (method == "HEAD" and "GET" in allowed)
]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return cast("tuple[str, int]", sock.getsockname())[1]


@pytest.mark.parametrize(("method", "path"), _REJECTED)
async def test_a_method_the_httpd_rejected_is_rejected_by_routing(method: str, path: str) -> None:
    calls: list[str] = []

    async def call_host(action: str, payload: dict[str, object]) -> Response:
        calls.append(action)
        return Response(b"{}", media_type="application/json")

    app = create_browser_app(
        call_host,
        gateway_token_digest=sha256(_BEARER.encode()).hexdigest(),
        monotonic=lambda: 0.0,
        wall_clock=lambda: 0.0,
        mint_session=lambda: "unused",
        # Nothing listens here: a request that reached the web proxy would answer 503, not 404/405.
        web_upstream_port=_free_port(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        response = await client.request(
            method, path, headers={"Authorization": f"Bearer {_BEARER}"}, content=b"{}"
        )
    assert response.status_code in {404, 405}, (method, path, response.status_code)
    assert calls == []
