from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

import httpx
from fastapi import Response

from meiva_meta_harness.browser_http.app import build_browser_fastapi_app
from meiva_meta_harness.browser_http.contracts.routes import USER_MESSAGES
from meiva_meta_harness.browser_http.tests.door_fakes import signed_in_web

_BEARER = "node-fixture-browser-bearer-user-messages"


async def test_user_messages_route_requires_auth_and_forwards_query(tmp_path: Path) -> None:
    seen: list[tuple[str, dict[str, object]]] = []
    snapshot = json.dumps(
        {
            "observed_at": "2026-12-26T04:00:00Z",
            "messages": [],
            "host_watermarks": {"node-a": "2026-12-26T02:00:00Z"},
            "unavailable_hosts": ["node-b"],
        }
    ).encode()

    async def call_host(action: str, payload: dict[str, object]) -> Response:
        seen.append((action, payload))
        return Response(snapshot, media_type="application/json")

    app = build_browser_fastapi_app(
        call_host,
        gateway_token_digest=sha256(_BEARER.encode()).hexdigest(),
        monotonic=lambda: 0.0,
        wall_clock=lambda: 0.0,
        mint_session=lambda: "unused",
        session_db_path=tmp_path / "sessions.sqlite3",
        admit=signed_in_web(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        denied = await client.post(USER_MESSAGES, json={})
        assert denied.status_code == 401

        invalid = await client.post(
            USER_MESSAGES,
            headers={"Authorization": f"Bearer {_BEARER}"},
            json={"extra": True},
        )
        assert invalid.status_code == 422

        naive = await client.post(
            USER_MESSAGES,
            headers={"Authorization": f"Bearer {_BEARER}"},
            json={"since": "2026-12-26T01:00:00"},  # time-bomb-ok: fixed fixture payload
        )
        assert naive.status_code == 422

        ok = await client.post(
            USER_MESSAGES,
            headers={"Authorization": f"Bearer {_BEARER}"},
            json={
                "since": "2026-12-26T01:00:00Z",  # time-bomb-ok: fixed fixture payload
                "since_by_host": {"node-a": "2026-12-26T02:00:00+00:00"},
                "limit_per_host": 100,
            },
        )
        assert ok.status_code == 200
        assert ok.headers["cache-control"] == "no-store"
        assert ok.json()["unavailable_hosts"] == ["node-b"]

    assert seen == [
        (
            "user-messages",
            {
                "since": "2026-12-26T01:00:00Z",  # time-bomb-ok: fixed fixture payload
                "since_by_host": {"node-a": "2026-12-26T02:00:00Z"},
                "limit_per_host": 100,
            },
        )
    ]
