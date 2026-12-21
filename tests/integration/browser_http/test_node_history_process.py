from collections.abc import Callable
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import TypedDict

import httpx
from pydantic import TypeAdapter

from meiva_meta_harness.agent_host.invocation.host_authority.authority_store import (
    AgentAuthorityStore,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from meiva_meta_harness.storage.schemas.host import HOST_DB
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    configure_node,
    get_when,
    seed_publications,
    serve_fixture,
    start_host,
)

_AGENT_ROUTE = f"/api/agents/{AGENT}"
_WRONG_TOKEN = "wrong-fixture-token-00000000000000000000"  # noqa: S105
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


async def _assert_current_publication_pages(web: httpx.AsyncClient, history: str) -> None:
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


async def test_active_agent_history_pages_current_publications(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    host_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    _ = seed_publications(home)
    config = configure_node(home, host_port)
    history = f"{_AGENT_ROUTE}/history"
    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=gateway_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        first = await get_when(web, history, lambda reply: reply.status_code == 200)
        assert first.status_code == 200
        await _assert_current_publication_pages(web, history)
    assert not (home / ".claude" / "launches").exists()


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
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        roster = await get_when(web, "/api/agents", lambda reply: reply.status_code == 200)
        assert _RECEIPT.validate_json(roster.content) == {
            "agents": [],
            "archived_agents": [str(AGENT)],
            "unavailable_hosts": [],
        }
        await _assert_current_publication_pages(web, history)
        assert (
            await web.get(history, headers={"Authorization": f"Bearer {_WRONG_TOKEN}"})
        ).status_code == 401
        assert (await web.get(f"/api/agents/{OTHER_AGENT}/history")).status_code == 404
        assert (await web.get(f"{_AGENT_ROUTE}/timeline")).status_code == 404

        saved = database.rename(database.with_suffix(".saved"))
        try:
            roster = await web.get("/api/agents")
            assert roster.status_code == 200
            assert _RECEIPT.validate_json(roster.content) == {"agents": [], "unavailable_hosts": []}
            assert not database.exists()
        finally:
            _ = saved.rename(database)

        _move_to_another_host(home)
        assert (await web.get(history)).status_code == 503
        roster = await web.get("/api/agents")
        assert roster.status_code == 200
        assert _RECEIPT.validate_json(roster.content) == {"agents": [], "unavailable_hosts": []}
    assert sha256(database.read_bytes()).digest() == before
    assert not (home / ".claude" / "launches").exists()


async def test_archived_agent_history_is_unavailable_without_publications(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    host_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    directory = home / "state" / "agents" / str(AGENT)
    directory.mkdir(parents=True)
    database = directory / "agent.db"
    AGENT_DB.ensure(database, darwin=False, timeout_s=3)
    with AGENT_DB.write(database, darwin=False, timeout_s=3) as conn:
        AgentAuthorityStore(CLUSTER, AGENT, "mini").initialize(conn)
        _ = conn.execute("DROP TABLE timeline_items")
    config = configure_node(home, host_port, activate=False)
    history = f"{_AGENT_ROUTE}/history"
    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=gateway_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        roster = await get_when(web, "/api/agents", lambda reply: reply.status_code == 200)
        assert _RECEIPT.validate_json(roster.content) == {
            "agents": [],
            "archived_agents": [str(AGENT)],
            "unavailable_hosts": [],
        }
        response = await web.get(history)
        assert response.status_code == 503


async def test_archived_agent_history_is_unavailable_with_a_malformed_row(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    host_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    database = seed_publications(home)
    with AGENT_DB.write(database, darwin=False, timeout_s=3) as conn:
        _ = conn.execute(
            "UPDATE timeline_items SET created_at = 'not-a-date' WHERE kind = 'assistant_message'"
        )
    config = configure_node(home, host_port, activate=False)
    history = f"{_AGENT_ROUTE}/history"
    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=gateway_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        _ = await get_when(web, "/api/agents", lambda reply: reply.status_code == 200)
        response = await web.get(history)
        assert response.status_code == 503


def _move_to_another_host(home: Path) -> None:
    with HOST_DB.write(home / "state" / "host.db", darwin=False, timeout_s=3) as conn:
        moved = conn.execute(
            "UPDATE host_agent_registry SET host_node = 'air' WHERE agent_uuid = ?",
            (str(AGENT),),
        )
    assert moved.rowcount == 1
