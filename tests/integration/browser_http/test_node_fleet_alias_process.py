"""Fleet aliases across real Host processes, `mini` and `air`."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, closing
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

import httpx
from pydantic import JsonValue, TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.host.create_agent import CreateAgentOptionsSnapshot
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.host_runtime.config import read_local_token
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.version_4 import (
    downgrade_to_version_6,
)
from meiva_meta_harness.browser_http.contracts.routes import MCP_LOCAL
from meiva_meta_harness.host.host_bootstrap import local_mcp_token_file, meiva_token_file
from meiva_meta_harness.storage.schemas.host import HOST_DB_VERSION
from tests.integration.browser_http.node_fixture import (
    AGENT,
    CLUSTER,
    HOST_TOKEN,
    configure_node,
    get_when,
    lease_fixture_ports,
    read_node_document,
    save_node_config,
    serve_fixture,
    start_host,
)

_OBJ = TypeAdapter(dict[str, object])
_OPTIONS = TypeAdapter(CreateAgentOptionsSnapshot)
_ROSTER = TypeAdapter(dict[str, list[dict[str, object]]])
_ROWS = TypeAdapter(list[tuple[str, int, str | None]])


class _Node:
    """One staged Host: its home, config and ports, and calls against it once it runs."""

    def __init__(self, home: Path, name: str, ports: Sequence[int]) -> None:
        self.home, self.name = home, name
        self.port, self.peer_port, self.gateway_port = ports
        home.mkdir()
        self.config = configure_node(home, self.port, sdk_peer_port=self.peer_port)

    def join(self, *peers: _Node) -> None:
        """(Re)write the bootstrap so this Host names `peers` as the rest of its fleet."""
        document = read_node_document(self.home, self.config)
        workspaces = self.home / "workspaces"
        workspaces.mkdir(mode=0o700, exist_ok=True)
        agents = TypeAdapter(list[dict[str, JsonValue]]).validate_python(document["agents"])
        document.update(
            node=self.name,
            antigravity="/usr/bin/false",
            workspace_root=str(workspaces),
            peer={
                "host": "127.0.0.1",
                "port": self.peer_port,
                "endpoints": {p.name: f"http://127.0.0.1:{p.peer_port}" for p in peers},
            },
            # Each Host runs its own seeded Agents; only `mini` has any.
            agents=[] if self.name == "air" else agents,
        )
        save_node_config(self.home, self.config, document)

    def table(self) -> dict[UUID, int | None]:
        """The alias rows in this Host's database; a reservation has no alias yet."""
        database = self.home / "state" / "host.db"
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as conn:
            rows = _ROWS.validate_python(
                object_of(
                    conn.execute("SELECT agent_uuid, alias, claim FROM fleet_aliases").fetchall
                )
            )
        return {UUID(agent): None if claim else alias for agent, alias, claim in rows}

    async def aliases(self) -> dict[UUID, int]:
        return {agent: alias for agent, alias in self.table().items() if alias is not None}

    def serve(self) -> AbstractAsyncContextManager[asyncio.subprocess.Process]:
        async def start(env: dict[str, str], log: BinaryIO) -> asyncio.subprocess.Process:
            return await start_host(
                self.home,
                self.config,
                {**env, "MEIVA_CONFIG_FETCH": "skip"},
                log,
                browser_port=self.gateway_port,
            )

        return serve_fixture(self.home, "host.log", start)

    async def ready(self, client: httpx.AsyncClient) -> None:
        # The Host opens this port last, and every call below goes to it.
        url = f"http://127.0.0.1:{self.gateway_port}"
        _ = await get_when(client, f"{url}/healthz", lambda r: r.status_code == 200)

    async def tool(
        self, client: httpx.AsyncClient, name: str, arguments: dict[str, object]
    ) -> tuple[bool, dict[str, object]]:
        token = read_local_token(local_mcp_token_file(self.home), home=self.home)
        response = await client.post(
            f"http://127.0.0.1:{self.gateway_port}{MCP_LOCAL}",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        )
        _ = response.raise_for_status()
        result = _OBJ.validate_python(_OBJ.validate_json(response.content)["result"])
        if result.get("isError") is True:
            return False, result
        return True, _OBJ.validate_python(result["structuredContent"])

    async def birth(self, client: httpx.AsyncClient, session: int) -> tuple[UUID, int | None]:
        """A new Agent, born the way a local client session claims one."""
        ok, claimed = await self.tool(
            client,
            "claim_identity",
            {
                "provider": "antigravity",
                "native_session_id": f"cf3d03c0-eee9-48d0-af68-{session:012d}",
                "label": f"Session {session}",
            },
        )
        assert ok, claimed
        alias = claimed["agent_alias"]
        assert alias is None or isinstance(alias, int)
        return UUID(str(claimed["agent_uuid"])), alias


async def _until(
    read: Callable[[], Awaitable[dict[UUID, int]]], ready: Callable[[dict[UUID, int]], bool]
) -> dict[UUID, int]:
    async with asyncio.timeout(20):
        while True:
            aliases = await read()
            if ready(aliases):
                return aliases
            await asyncio.sleep(0.1)


def _pair(root: Path) -> tuple[_Node, _Node]:
    ports = lease_fixture_ports(6)
    return _Node(root / "mini", "mini", ports[:3]), _Node(root / "air", "air", ports[3:])


async def test_every_host_holds_the_same_aliases_and_a_missing_one_stops_claims(
    tmp_path: Path,
) -> None:
    mini, air = _pair(tmp_path.resolve())
    mini.join(air)
    air.join(mini)
    async with httpx.AsyncClient(trust_env=False, timeout=20) as client, mini.serve():
        await mini.ready(client)
        async with air.serve():
            await air.ready(client)
            born = await asyncio.gather(
                *(mini.birth(client, n) for n in (1, 2, 3)),
                *(air.birth(client, n) for n in (4, 5, 6)),
            )
            # A birth waits for no other Host; the next round names the Agent.
            assert all(alias is None for _, alias in born)
            agents = {agent for agent, _ in born}
            on_mini = await _until(mini.aliases, lambda a: agents <= a.keys())
            on_air = await _until(air.aliases, lambda a: agents <= a.keys())
            assert on_mini == on_air
            assert sorted(on_mini.values()) == list(range(1, len(on_mini) + 1))

        # One Host is away: a birth still works, a claim says why it cannot and holds nothing.
        late, alias = await mini.birth(client, 7)
        assert alias is None
        ok, refusal = await mini.tool(client, "claim_alias", {"caller": str(late)})
        assert not ok and "air did not answer" in json.dumps(refusal)
        assert late not in mini.table()

        async with air.serve():
            await air.ready(client)
            # Right after a restart a claim may not reach the peer yet; try again.
            async with asyncio.timeout(20):
                while True:
                    ok, claimed = await mini.tool(client, "claim_alias", {"caller": str(late)})
                    if ok:
                        break
                    await asyncio.sleep(0.2)
            assert (await air.aliases())[late] == claimed["agent_alias"]


async def test_a_new_host_copies_the_whole_table(tmp_path: Path) -> None:
    mini, air = _pair(tmp_path.resolve())
    mini.join()
    async with httpx.AsyncClient(trust_env=False, timeout=20) as client:
        async with mini.serve():
            await mini.ready(client)
            born, alias = await mini.birth(client, 1)
            # A Host alone names a newborn at once.
            assert alias is not None
            held = await mini.aliases()
        mini.join(air)
        air.join(mini)
        # The new Host is up first: it finds nobody to read, and copies when `mini` then asks it.
        async with air.serve():
            await air.ready(client)
            async with mini.serve():
                await mini.ready(client)
                copied = await _until(air.aliases, lambda a: born in a)
                assert copied.items() >= held.items()


async def test_an_old_database_opens_empty_and_aliases_loaded_by_hand_are_kept(
    tmp_path: Path,
) -> None:
    node, _ = _pair(tmp_path.resolve())
    node.join()
    database = node.home / "state" / "host.db"
    downgrade_to_version_6(database)
    with closing(sqlite3.connect(database)) as conn, conn:
        _ = conn.execute("DELETE FROM host_agent_numbers")
    async with httpx.AsyncClient(trust_env=False, timeout=20) as client:
        async with node.serve():
            await node.ready(client)
        with closing(sqlite3.connect(database)) as conn:
            assert object_of(conn.execute("PRAGMA user_version").fetchone) == (HOST_DB_VERSION,)

        # What the one-time script writes, with every Host stopped.
        with closing(sqlite3.connect(database)) as conn, conn:
            _ = conn.execute("DELETE FROM fleet_aliases")
            _ = conn.execute(
                "INSERT INTO fleet_aliases (agent_uuid, alias) VALUES (?, 1)", (str(AGENT),)
            )
        async with node.serve():
            await node.ready(client)
            born, alias = await node.birth(client, 1)
            held = await node.aliases()
            assert held[AGENT] == 1 and held[born] == alias and alias != 1


async def test_a_fresh_single_machine_names_its_first_agent_1(tmp_path: Path) -> None:
    home = tmp_path.resolve() / "home"
    workspaces = tmp_path.resolve() / "workspaces"
    for directory in (home, workspaces):
        directory.mkdir(mode=0o700)
    credentials = home / "credentials"
    _ = credentials.write_text("ANTHROPIC_API_KEY=fixture-model-key\n", encoding="utf-8")
    credentials.chmod(0o600)
    token = meiva_token_file(home)
    _ = token.write_text(HOST_TOKEN, encoding="ascii")
    token.chmod(0o600)
    port, gateway_port = lease_fixture_ports(2)
    config = home / "host.json"
    document = {
        "node": "mini",
        "cluster": CLUSTER,
        "port": port,
        "poll_s": 0.05,
        "enable_sdk": True,
        "meiva_harness_executable": str(Path(sys.executable).with_name("meiva-harness")),
        "credentials_file": credentials.name,
        "workspace_root": str(workspaces),
    }
    _ = config.write_text(json.dumps(document), encoding="utf-8")
    seed = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "meiva_meta_harness.agent_host.invocation.host_runtime.registry.seed",
        "--home",
        str(home),
        "--config",
        str(config),
        env={"HOME": str(home), "PATH": os.defpath, "MEIVA_HOME": str(home)},
    )
    assert await seed.wait() == 0

    async def start(env: dict[str, str], log: BinaryIO) -> asyncio.subprocess.Process:
        env = {**env, "MEIVA_CONFIG_FETCH": "skip"}
        return await start_host(home, config, env, log, browser_port=gateway_port)

    async with (
        serve_fixture(home, "host.log", start),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
            timeout=30,
        ) as client,
    ):
        options = await get_when(client, "/api/agents/create-options", lambda r: r.is_success)
        offered = _OPTIONS.validate_json(options.content)
        (machine,) = offered.machines
        offer = next(h for h in machine.harnesses if h.harness == Harness.MEIVA)
        assert offer.launchable, offer.reason
        model = next(m for m in offer.models if m.id.startswith("claude"))
        efforts = model.reasoning_effort_options
        created = await client.post(
            "/api/agents",
            json={
                "machine": "mini",
                "harness": offer.harness,
                "model": model.id,
                "reasoning_effort": efforts[0] if efforts else None,
                "label": "First",
            },
        )
        assert created.status_code == 201, created.text
        assert _OBJ.validate_json(created.content)["alias"] == 1
        # The sidebar reads the roster.
        roster = await client.get("/api/agents")
        (row,) = _ROSTER.validate_json(roster.content)["agents"]
        assert row["alias"] == 1
