from collections.abc import Callable
from functools import partial
from hashlib import sha256
from pathlib import Path

import httpx
from pydantic import TypeAdapter

from meiva_meta_harness.agent_host.invocation.host_authority.authority_store import (
    AgentAuthorityStore,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
)
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from meiva_meta_harness.storage.schemas.host import HOST_DB
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    configure_node,
    get_when,
    serve_fixture,
    start_host,
)

_AGENT_ROUTE = f"/api/agents/{AGENT}"
_RECEIPT = TypeAdapter(dict[str, object])


async def test_the_roster_lists_an_archived_agent_without_touching_its_database(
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
    before = sha256(database.read_bytes()).digest()
    config = configure_node(home, host_port, activate=False)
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
        roster = await web.get("/api/agents")
        assert roster.status_code == 200
        assert _RECEIPT.validate_json(roster.content) == {"agents": [], "unavailable_hosts": []}
    assert sha256(database.read_bytes()).digest() == before
    assert not (home / ".claude" / "launches").exists()


def _move_to_another_host(home: Path) -> None:
    with HOST_DB.write(home / "state" / "host.db", darwin=False, timeout_s=3) as conn:
        moved = conn.execute(
            "UPDATE host_agent_registry SET host_node = 'air' WHERE agent_uuid = ?",
            (str(AGENT),),
        )
    assert moved.rowcount == 1
