from collections.abc import Callable
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import TypedDict

import httpx
from pydantic import TypeAdapter

from base.cluster.authority.peer_contract.tests.ids import AGENT, OTHER_AGENT
from base.db.sqlite.write import write_transaction
from tests.integration.browser_http.node_fixture import (
    GATEWAY_TOKEN,
    HOST_TOKEN,
    configure_node,
    get_when,
    seed_publications,
    serve_fixture,
    start_host,
)

_AGENT_ROUTE = f"/api/agents/{AGENT}"
_RECEIPT = TypeAdapter(dict[str, object])


class _HistoryEntry(TypedDict):
    publication_id: str
    created_at: str
    content: str | None
    reply_unavailable: bool
    seen: bool


class _HistoryPage(TypedDict):
    entries: list[_HistoryEntry]
    next_after_id: str | None


_PAGE = TypeAdapter(_HistoryPage)


async def test_archived_agent_history_pages_current_publications(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    host_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    database = seed_publications(home)
    before = sha256(database.read_bytes()).digest()
    config = configure_node(home, host_port, activate=False)
    history = f"{_AGENT_ROUTE}/history"
    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=gateway_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        roster = await get_when(web, "/api/agents", lambda reply: reply.status_code == 200)
        assert _RECEIPT.validate_json(roster.content) == {
            "agents": [],
            "archived_agents": [str(AGENT)],
        }
        first = await web.get(history, params={"limit": 1})
        assert first.status_code == 200 and first.headers["Cache-Control"] == "no-store"
        assert _PAGE.validate_json(first.content) == {
            "entries": [
                {
                    "publication_id": "12000",
                    "created_at": "2026-09-01T00:00:00+00:00",
                    "content": "A published answer",
                    "reply_unavailable": False,
                    "seen": True,
                }
            ],
            "next_after_id": "12000",
        }
        second = await web.get(history, params={"after_id": "12000"})
        assert second.status_code == 200
        assert _PAGE.validate_json(second.content) == {
            "entries": [
                {
                    "publication_id": "9007199254740993",
                    "created_at": "2026-09-01T00:00:00+00:00",
                    "content": None,
                    "reply_unavailable": True,
                    "seen": False,
                }
            ],
            "next_after_id": None,
        }
        assert (
            await web.get(history, headers={"Authorization": f"Bearer {HOST_TOKEN}"})
        ).status_code == 401
        assert (await web.get(f"/api/agents/{OTHER_AGENT}/history")).status_code == 404
        assert (await web.get(f"{_AGENT_ROUTE}/timeline")).status_code == 404

        _move_to_another_host(home)
        assert (await web.get(history)).status_code == 503
        roster = await web.get("/api/agents")
        assert roster.status_code == 200
        assert _RECEIPT.validate_json(roster.content) == {"agents": []}
    assert sha256(database.read_bytes()).digest() == before
    assert not (home / ".claude" / "launches").exists()


def _move_to_another_host(home: Path) -> None:
    with write_transaction(home / "state" / "host.db", darwin=False, timeout_s=3) as conn:
        moved = conn.execute(
            "UPDATE host_agent_registry SET host_node = 'air' WHERE agent_uuid = ?",
            (str(AGENT),),
        )
    assert moved.rowcount == 1
