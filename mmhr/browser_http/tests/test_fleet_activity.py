from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

import httpx
from fastapi import Response

from mmhr.browser_http.app import build_browser_fastapi_app
from mmhr.browser_http.contracts.routes import FLEET_ACTIVITY
from mmhr.browser_http.tests.door_fakes import signed_in_web

_BEARER = "node-fixture-browser-bearer-fleet-activity"


async def test_fleet_activity_route_requires_auth_and_forwards_query(tmp_path: Path) -> None:
    seen: list[tuple[str, dict[str, object]]] = []
    snapshot = json.dumps(
        {
            "observed_at": "2026-12-26T04:00:00Z",
            "messages": [],
            "metrics_by_host": {
                "node-a": {
                    "user_messages": 0,
                    "spawned_agents": 1,
                    "turns": 2,
                    "failed_turns": 0,
                    "active_work_seconds": 15.0,
                    "model_calls": 2,
                    "tokens_in": 100,
                    "tokens_out": 50,
                    "tokens_reasoning": 0,
                    "cache_read": 0,
                    "cost_usd": 0.05,
                    "messages_truncated": False,
                }
            },
            "totals": {
                "user_messages": 0,
                "spawned_agents": 1,
                "turns": 2,
                "failed_turns": 0,
                "active_work_seconds": 15.0,
                "model_calls": 2,
                "tokens_in": 100,
                "tokens_out": 50,
                "tokens_reasoning": 0,
                "cache_read": 0,
                "cost_usd": 0.05,
            },
            "top_agents": [],
            "failed_turn_samples": [],
            "host_watermarks": {"node-a": "2026-12-26T04:00:00Z"},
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
        denied = await client.post(FLEET_ACTIVITY, json={})
        assert denied.status_code == 401

        invalid = await client.post(
            FLEET_ACTIVITY,
            headers={"Authorization": f"Bearer {_BEARER}"},
            json={"extra": True},
        )
        assert invalid.status_code == 422

        naive = await client.post(
            FLEET_ACTIVITY,
            headers={"Authorization": f"Bearer {_BEARER}"},
            json={"since": "2026-12-26T01:00:00"},  # time-bomb-ok: fixed fixture payload
        )
        assert naive.status_code == 422

        ok = await client.post(
            FLEET_ACTIVITY,
            headers={"Authorization": f"Bearer {_BEARER}"},
            json={
                "since": "2026-12-26T01:00:00Z",  # time-bomb-ok: fixed fixture payload
                "since_by_host": {"node-a": "2026-12-26T02:00:00+00:00"},
                "exclude_agents": ["0198c1a0-0000-7000-8000-000000000301"],
                "include_messages": False,
                "include_peer_activity": True,
                "peer_exclude_agent": 101,
                "limit_per_host": 100,
                "top_agents_limit": 5,
                "failed_turns_limit": 3,
            },
        )
        assert ok.status_code == 200
        assert ok.headers["cache-control"] == "no-store"
        assert ok.json()["unavailable_hosts"] == ["node-b"]

    assert seen == [
        (
            "fleet-activity",
            {
                "since": "2026-12-26T01:00:00Z",  # time-bomb-ok: fixed fixture payload
                "since_by_host": {"node-a": "2026-12-26T02:00:00Z"},
                "exclude_agents": ["0198c1a0-0000-7000-8000-000000000301"],
                "include_messages": False,
                "include_peer_activity": True,
                "peer_exclude_agent": 101,
                "limit_per_host": 100,
                "top_agents_limit": 5,
                "failed_turns_limit": 3,
            },
        )
    ]
