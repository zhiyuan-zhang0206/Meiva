import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import httpx
import pytest

from base.api_contracts.host.agent_roster import RosterAgent
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import AgentHome
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    DirectoryUnavailableError,
    HostDirectorySnapshot,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, OTHER_AGENT
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.user.directory import PeerDirectory


def directory_reply(node: str, *, runs_it: bool) -> bytes:
    row = RosterAgent(
        agent=AGENT if runs_it else OTHER_AGENT,
        harness="codex",
        node=node,
        display_to_user=True,
        alias=None,
        label=None,
        last_active_at=None,
    )
    return HostDirectorySnapshot(node=node, agents=(row,)).wire()


@asynccontextmanager
async def _directory(hosts: dict[str, str]) -> AsyncGenerator[PeerDirectory]:
    """Each Host `has` the Agent, `lacks` it, is `down`, or never answers (`silent`)."""

    async def peer(request: httpx.Request) -> httpx.Response:
        node = request.url.host
        if hosts[node] == "silent":
            _ = await asyncio.Event().wait()
        if hosts[node] == "down":
            raise httpx.ConnectError("off", request=request)
        return httpx.Response(200, content=directory_reply(node, runs_it=hosts[node] == "has"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(peer)) as client:
        exchange = AgentMessagePeerExchange(client, lambda node: httpx.URL(f"http://{node}"))
        yield PeerDirectory(exchange, "here", frozenset(hosts))


async def test_a_read_does_not_wait_for_a_host_that_never_answers() -> None:
    async with _directory({"home": "has", "mute": "silent", "spare": "lacks"}) as directory:
        async with asyncio.timeout(1):
            assert await directory.locate_for_read(AGENT) == AgentHome("home")
        # Nothing is left asking.
        assert [task for task in asyncio.all_tasks() if not task.done()] == [asyncio.current_task()]


@pytest.mark.parametrize(
    "hosts",
    [
        {"before": "lacks", "after": "has"},
        {"spare": "lacks", "other": "lacks"},
        {"home": "has", "off": "down"},
    ],
)
async def test_a_read_finds_what_delivery_finds(hosts: dict[str, str]) -> None:
    async with _directory(hosts) as directory:
        read = await directory.locate_for_read(AGENT)
        try:
            delivery = await directory.locate(AGENT)
        except DirectoryUnavailableError:
            # Delivery needs every Host to answer; a read needs only the one that has the file.
            assert "off" in hosts
        else:
            assert read == delivery


async def test_an_unclaimed_agent_with_a_host_down_is_not_called_missing() -> None:
    async with _directory({"spare": "lacks", "off": "down"}) as directory:
        with pytest.raises(DirectoryUnavailableError, match="off"):
            _ = await directory.locate_for_read(AGENT)


async def test_two_claimants_are_refused_by_delivery_and_not_noticed_by_a_read() -> None:
    async with _directory({"one": "has", "two": "has"}) as directory:
        with pytest.raises(DirectoryUnavailableError):
            _ = await directory.locate(AGENT)
        home = await directory.locate_for_read(AGENT)
        assert home is not None and home.node in {"one", "two"}
