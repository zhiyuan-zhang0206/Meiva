from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from fastapi import Response

from meiva_meta_harness.browser_http.app import build_browser_fastapi_app

_BEARER = "node-fixture-browser-bearer-live-roster"
_UUID = "0190a000-0000-7000-8000-00000000f00d"


async def _roster(query: str, session_db: Path) -> tuple[int, list[tuple[str, dict[str, object]]]]:
    calls: list[tuple[str, dict[str, object]]] = []

    async def call_host(action: str, payload: dict[str, object]) -> Response:
        calls.append((action, payload))
        return Response(b'{"agents":[]}', media_type="application/json")

    app = build_browser_fastapi_app(
        call_host,
        gateway_token_digest=sha256(_BEARER.encode()).hexdigest(),
        monotonic=lambda: 0.0,
        wall_clock=lambda: 0.0,
        mint_session=lambda: "unused",
        session_db_path=session_db,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        response = await client.get(
            f"/api/chat/live/agents{query}", headers={"Authorization": f"Bearer {_BEARER}"}
        )
    return response.status_code, calls


# meiva:note
# The opened Agent travels to the host as the roster's focus, so a hidden worker can be opened
# by alias or UUID; anything else is refused before the host is asked.
@pytest.mark.parametrize(
    ("query", "payload"),
    [("", {}), ("?focus=11001", {"focus": "11001"}), (f"?focus={_UUID}", {"focus": _UUID})],
)
async def test_the_live_roster_forwards_only_a_well_formed_focus(
    query: str, payload: dict[str, object], tmp_path: Path
) -> None:
    assert await _roster(query, tmp_path / "sessions.sqlite3") == (
        200,
        [("user-live-agents", payload)],
    )


@pytest.mark.parametrize("query", ["?focus=0", "?focus=x", "?focus=01234"])
async def test_a_malformed_focus_never_reaches_the_host(query: str, tmp_path: Path) -> None:
    status, calls = await _roster(query, tmp_path / "sessions.sqlite3")
    assert status == 422 and calls == []
