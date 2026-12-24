"""A real Host reads its Agents into memory once, and checks them together as it does."""

from __future__ import annotations

import asyncio
from collections import Counter
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    MeivaHarnessProfile,
    NodeConfig,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import (
    seeded_registry,
)
from meiva_meta_harness.deploy_tools.composition.tests.host.boot_fixture import (
    TOKEN,
    booted_host,
    write_bootstrap,
)
from meiva_meta_harness.deploy_tools.composition.tests.watched_host import COUNT_ENTRIES, ENTRIES
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from meiva_meta_harness.host.host_bootstrap import meiva_token_file


def _node(tmp_path: Path, port: int) -> tuple[Path, Path]:
    home = tmp_path.resolve() / "node"
    for name in ("", ".claude", ".codex", "workspace"):
        (home / name).mkdir()
    config = home / "host.json"
    write_bootstrap(
        config,
        NodeConfig(
            node="mini",
            cluster=CLUSTER,
            port=port,
            claude=Path("/usr/bin/false"),
            meiva_harness_executable=Path("/usr/bin/false"),
        ),
    )
    _ = meiva_token_file(home).write_text(TOKEN)
    meiva_token_file(home).chmod(0o600)
    return home, config


async def _entries_in_memory(client: httpx.AsyncClient, home: Path) -> Counter[str]:
    (home / COUNT_ENTRIES).touch()
    async with asyncio.timeout(30):
        while not (home / ENTRIES).is_file():
            _ = await client.post("/host-local/roster", json={})
            await asyncio.sleep(0.05)
    return Counter(TypeAdapter(list[str]).validate_json((home / ENTRIES).read_bytes()))


async def test_a_running_host_has_each_entry_in_memory_once(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    home, config = _node(tmp_path, unused_tcp_port)
    _ = seeded_registry(
        home,
        AgentConfig(agent=AGENT, workspace=home / "workspace", activate=True),
        AgentConfig(agent=OTHER_AGENT, workspace=home / "workspace", activate=False),
    )

    async with booted_host(home, config, unused_tcp_port, "host.log") as client:
        entries = await _entries_in_memory(client, home)

    assert entries == {str(AGENT): 1, str(OTHER_AGENT): 1}


async def test_a_host_refuses_agents_that_share_a_thread(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    home, config = _node(tmp_path, unused_tcp_port)
    _ = seeded_registry(
        home,
        *(
            AgentConfig(
                agent=agent,
                workspace=home / "workspace",
                activate=False,
                harness=Harness.MEIVA,
                model="any",
                meiva_harness=MeivaHarnessProfile(thread_id=42, delivery="prefix"),
            )
            for agent in (AGENT, OTHER_AGENT)
        ),
    )

    with pytest.raises(AssertionError):
        async with booted_host(home, config, unused_tcp_port, "host.log"):
            pytest.fail("the Host started")

    log = (home / "logs" / "host.jsonl").read_text() + (home / "host.log").read_text()
    assert "thread IDs on this node must be unique" in log


async def test_a_host_without_a_seeded_registry_does_not_start(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    home, config = _node(tmp_path, unused_tcp_port)

    with pytest.raises(AssertionError):
        async with booted_host(home, config, unused_tcp_port, "host.log"):
            pytest.fail("the Host started")

    log = (home / "logs" / "host.jsonl").read_text() + (home / "host.log").read_text()
    assert "host.db has no Agent registry" in log
