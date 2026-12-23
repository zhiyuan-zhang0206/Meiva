import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Generator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from uuid import UUID

import httpx
import pytest

from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.file_routes import (
    LocalFileStreams,
)
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.to_user.host_workspace import FileMediaQuery
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.user.directory import PeerDirectory
from meiva_meta_harness.fleet.user.file_stream import FileEndpoint
from meiva_meta_harness.fleet.user.tests.test_directory_read_lookup import directory_reply
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.fleet.user.user_wire import USER_DIRECTORY_PATH

_FILE = b"the file"


class _Here:
    """The entry Host: the Agent is `absent`, `left` it, `runs` on it, or `arrives` once a peer
    has refused."""

    def __init__(self, state: str, asked: list[str]) -> None:
        self.state = state
        self.asked = asked
        self.node = SimpleNamespace(local_node="here")

    def hosted_here(self, _agent: UUID) -> bool:
        return self.state in {"left", "runs"} or (self.state == "arrives" and bool(self.asked))

    def is_known_host(self, _node: str) -> bool:
        return True

    @contextmanager
    def local_turn_transaction(self, *_args: object, **_options: object) -> Generator[None]:
        self.asked.append("here")
        if self.state == "left":
            raise NotCurrentHostError("the Agent left")
        yield


async def _nowhere(_alias: int) -> None:
    return None


@asynccontextmanager
async def _endpoint(
    hosts: dict[str, str], *, here: str = "absent", workspace: Path = Path()
) -> AsyncGenerator[tuple[FileEndpoint, list[str]]]:
    """Each Host claims the Agent and answers a file request with its value, a code or `file`."""
    asked: list[str] = []
    entry = _Here(here, asked)

    async def body() -> AsyncIterator[bytes]:
        yield _FILE

    async def peer(request: httpx.Request) -> httpx.Response:
        node = request.url.host
        if request.url.path == USER_DIRECTORY_PATH:
            if hosts[node] == "file":
                await asyncio.sleep(0.02)
            return httpx.Response(200, content=directory_reply(node, runs_it=True))
        asked.append(node)
        if hosts[node] != "file":
            return httpx.Response(409, content=json.dumps({"code": hosts[node]}).encode())
        headers = {
            "content-type": "video/mp4",
            "X-Meiva-Stream-Host": node,
            "X-Meiva-File-Length": str(len(_FILE)),
        }
        return httpx.Response(200, headers=headers, content=body())

    async with httpx.AsyncClient(transport=httpx.MockTransport(peer)) as client:
        exchange = AgentMessagePeerExchange(client, lambda node: httpx.URL(f"http://{node}"))
        relay = SimpleNamespace(
            local=entry,
            directory=PeerDirectory(exchange, "here", frozenset(hosts)),
            exchange=exchange,
        )
        local = LocalFileStreams(cast("HostLocalWrites", entry), {AGENT: workspace})
        yield FileEndpoint(local, _nowhere, cast("UserRelay", relay)), asked


async def _read(endpoint: FileEndpoint) -> tuple[int, bytes]:
    async with endpoint.open(AGENT, FileMediaQuery(path="clip.mp4")) as reply:
        return reply.status, b"".join([part async for part in reply.chunks])


@pytest.mark.parametrize("code", ["file_placement_changed", "not_home"])
async def test_a_host_that_no_longer_runs_the_agent_is_passed_over(code: str) -> None:
    # Both claim the Agent, and the one it left is always the first to say so.
    async with _endpoint({"before": code, "now": "file"}) as (endpoint, asked):
        assert await _read(endpoint) == (200, _FILE)
        assert asked == ["before", "now"]


async def test_the_refusal_is_answered_when_no_other_host_claims_the_agent() -> None:
    async with _endpoint({"before": "file_placement_changed"}) as (endpoint, asked):
        assert await _read(endpoint) == (409, b'{"code": "file_placement_changed"}')
        assert asked == ["before"]


async def test_an_agent_that_left_the_entry_host_is_read_where_it_went() -> None:
    async with _endpoint({"now": "file"}, here="left") as (endpoint, asked):
        assert await _read(endpoint) == (200, _FILE)
        assert asked == ["here", "now"]


async def test_an_agent_that_moved_to_the_entry_host_is_read_there(tmp_path: Path) -> None:
    workspace = tmp_path.resolve()
    _ = (workspace / "clip.mp4").write_bytes(_FILE)
    async with _endpoint(
        {"before": "file_placement_changed"}, here="arrives", workspace=workspace
    ) as (endpoint, asked):
        assert await _read(endpoint) == (200, _FILE)
        assert asked == ["before", "here"]


async def test_an_agent_that_left_and_is_nowhere_is_refused_to_browser_and_peer() -> None:
    async with _endpoint({}, here="left") as (endpoint, _):
        assert await _read(endpoint) == (409, b'{"code": "file_placement_changed"}')
        request = {"ingress": "peer", "read": {"agent": str(AGENT), "path": "clip.mp4"}}
        status, body, *_ = await endpoint.receive(json.dumps(request).encode())
        assert (status, body) == (409, b'{"code": "file_placement_changed"}')


async def test_the_other_host_is_asked_once() -> None:
    stale = "file_placement_changed"
    async with _endpoint({"one": stale, "two": stale, "three": stale}) as (endpoint, asked):
        assert (await _read(endpoint))[0] == 409
        assert len(asked) == 2 and len(set(asked)) == 2


async def test_another_refusal_is_not_retried() -> None:
    async with _endpoint({"one": "file_changed", "two": "file_changed"}) as (endpoint, asked):
        assert (await _read(endpoint))[0] == 409
        assert len(asked) == 1
