from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from fastapi import Response

from meiva_meta_harness.browser_http.app import build_browser_fastapi_app
from meiva_meta_harness.browser_http.tests.door_fakes import signed_in_web

_BEARER = "node-fixture-browser-bearer-live-roster"
_UUID = "0190a000-0000-7000-8000-00000000f00d"


async def _roster(query: str, session_db: Path) -> tuple[int, list[str | None]]:
    opened: list[str | None] = []

    async def call_host(_action: str, _payload: dict[str, object]) -> Response:
        raise AssertionError("The stream must use its own port")

    @asynccontextmanager
    async def open_roster(focus: str | None) -> AsyncGenerator[AsyncIterator[bytes]]:
        opened.append(focus)

        async def frames() -> AsyncIterator[bytes]:
            for frame in ():
                yield frame

        yield frames()

    app = build_browser_fastapi_app(
        call_host,
        gateway_token_digest=sha256(_BEARER.encode()).hexdigest(),
        monotonic=lambda: 0.0,
        wall_clock=lambda: 0.0,
        mint_session=lambda: "unused",
        session_db_path=session_db,
        open_roster=open_roster,
        admit=signed_in_web(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        response = await client.get(
            f"/api/chat/live/agents/stream{query}",
            headers={"Authorization": f"Bearer {_BEARER}"},
        )
    return response.status_code, opened


# meiva:note
# The opened Agent travels to the host as the list's focus, so a hidden worker can be opened
# by alias or UUID; anything else is refused before the host is asked.
@pytest.mark.parametrize(
    ("query", "focus"), [("", None), ("?focus=11001", "11001"), (f"?focus={_UUID}", _UUID)]
)
async def test_the_live_roster_forwards_only_a_well_formed_focus(
    query: str, focus: str | None, tmp_path: Path
) -> None:
    assert await _roster(query, tmp_path / "sessions.sqlite3") == (200, [focus])


@pytest.mark.parametrize("query", ["?focus=0", "?focus=x", "?focus=01234"])
async def test_a_malformed_focus_never_reaches_the_host(query: str, tmp_path: Path) -> None:
    status, opened = await _roster(query, tmp_path / "sessions.sqlite3")
    assert status == 422 and opened == []


@pytest.mark.parametrize("ref", ["9126", _UUID])
async def test_chat_view_forwards_alias_and_uuid_refs(ref: str, tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    async def call_host(action: str, payload: dict[str, object]) -> Response:
        calls.append((action, payload))
        return Response(b"{}", media_type="application/json")

    @asynccontextmanager
    async def open_roster(_focus: str | None) -> AsyncGenerator[AsyncIterator[bytes]]:
        async def frames() -> AsyncIterator[bytes]:
            for frame in ():
                yield frame

        yield frames()

    app = build_browser_fastapi_app(
        call_host,
        gateway_token_digest=sha256(_BEARER.encode()).hexdigest(),
        monotonic=lambda: 0.0,
        wall_clock=lambda: 0.0,
        mint_session=lambda: "unused",
        session_db_path=tmp_path / "sessions.sqlite3",
        open_roster=open_roster,
        admit=signed_in_web(),
    )
    command = {"action": "set_chat_visibility", "hidden": True}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        response = await client.post(
            f"/api/agents/{ref}/view",
            json=command,
            headers={"Authorization": f"Bearer {_BEARER}"},
        )
    assert response.status_code == 200
    assert calls == [
        (
            "user-scoped",
            {
                "action": "set_chat_visibility",
                "agent": ref,
                "values": {"agent": ref, "command": command},
            },
        )
    ]
