import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Generator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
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
from meiva_meta_harness.fleet.user.file_stream import FileEndpoint
from meiva_meta_harness.fleet.user.user_relay import UserRelay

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


@dataclass
class _Body(httpx.AsyncByteStream):
    """A file reply that records whether its reader let go of it."""

    node: str
    closed: list[str]

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield _FILE

    async def aclose(self) -> None:
        self.closed.append(self.node)


@dataclass
class _Peers:
    """Each Host answers a file request with its value: a refusal code, `file`, `slow` (the file,
    after the others), `silent` (never), `down`, or `broken` (a refusal without a code)."""

    hosts: dict[str, str]
    asked: list[str] = field(default_factory=list[str])
    closed: list[str] = field(default_factory=list[str])
    dropped: list[str] = field(default_factory=list[str])

    async def answer(self, request: httpx.Request) -> httpx.Response:
        node = request.url.host
        state = self.hosts[node]
        self.asked.append(node)
        if state == "down":
            raise httpx.ConnectError("off", request=request)
        if state == "broken":
            return httpx.Response(503)
        if state == "silent":
            try:
                _ = await asyncio.Event().wait()
            finally:
                self.dropped.append(node)
        if state not in {"file", "slow"}:
            return httpx.Response(409, content=json.dumps({"code": state}).encode())
        if state == "slow":
            await asyncio.sleep(0.02)
        headers = {
            "content-type": "video/mp4",
            "X-Meiva-Stream-Host": node,
            "X-Meiva-File-Length": str(len(_FILE)),
        }
        return httpx.Response(200, headers=headers, stream=_Body(node, self.closed))


@asynccontextmanager
async def _endpoint(
    hosts: dict[str, str], *, here: str = "absent", workspace: Path = Path()
) -> AsyncGenerator[tuple[FileEndpoint, _Peers]]:
    peers = _Peers(hosts)
    entry = _Here(here, peers.asked)

    exchange = AgentMessagePeerExchange(
        lambda node: httpx.URL(f"http://{node}"), transport=httpx.MockTransport(peers.answer)
    )
    relay = SimpleNamespace(local=entry, peer_nodes=frozenset(hosts), exchange=exchange)
    local = LocalFileStreams(cast("HostLocalWrites", entry), {AGENT: workspace})
    yield FileEndpoint(local, _nowhere, cast("UserRelay", relay)), peers


async def _read(endpoint: FileEndpoint) -> tuple[int, bytes]:
    async with asyncio.timeout(1), endpoint.open(AGENT, FileMediaQuery(path="clip.mp4")) as reply:
        return reply.status, b"".join([part async for part in reply.chunks])


def _refused(code: str) -> bytes:
    return json.dumps({"code": code}).encode()


async def test_the_host_that_runs_the_agent_answers_and_the_others_are_dropped() -> None:
    hosts = {"spare": "agent_not_found", "home": "file", "mute": "silent", "off": "down"}
    async with _endpoint(hosts) as (endpoint, peers):
        assert await _read(endpoint) == (200, _FILE)
        assert sorted(peers.asked) == sorted(hosts)
        assert peers.dropped == ["mute"]
        assert peers.closed == ["home"]
        # Nothing is left asking.
        assert [task for task in asyncio.all_tasks() if not task.done()] == [asyncio.current_task()]


async def test_a_second_stream_that_was_not_chosen_is_closed() -> None:
    async with _endpoint({"one": "file", "two": "file"}) as (endpoint, peers):
        assert await _read(endpoint) == (200, _FILE)
        assert sorted(peers.closed) == ["one", "two"]


async def test_a_slower_host_is_waited_for_past_the_refusals() -> None:
    async with _endpoint({"before": "file_placement_changed", "now": "slow"}) as (endpoint, _):
        assert await _read(endpoint) == (200, _FILE)


async def test_an_agent_no_host_runs_is_not_found() -> None:
    async with _endpoint({"one": "agent_not_found", "two": "agent_not_found"}) as (endpoint, _):
        assert await _read(endpoint) == (404, _refused("agent_not_found"))


@pytest.mark.parametrize("silence", ["down", "broken"])
async def test_an_unclaimed_agent_with_a_host_down_is_not_called_missing(silence: str) -> None:
    async with _endpoint({"spare": "agent_not_found", "off": silence}) as (endpoint, _):
        status, body = await _read(endpoint)
        assert (status, json.loads(body)) == (503, {"code": "file_host_unreachable"})


async def test_the_refusal_is_answered_when_no_other_host_claims_the_agent() -> None:
    hosts = {"before": "file_placement_changed", "spare": "agent_not_found"}
    async with _endpoint(hosts) as (endpoint, _):
        assert await _read(endpoint) == (409, _refused("file_placement_changed"))


async def test_what_the_home_host_says_about_the_file_is_the_answer() -> None:
    hosts = {"home": "file_not_found", "spare": "agent_not_found"}
    async with _endpoint(hosts) as (endpoint, _):
        status, body = await _read(endpoint)
        assert (status, json.loads(body)) == (409, {"code": "file_not_found"})


async def test_an_agent_that_left_the_entry_host_is_read_where_it_went() -> None:
    async with _endpoint({"now": "file"}, here="left") as (endpoint, peers):
        assert await _read(endpoint) == (200, _FILE)
        assert peers.asked == ["here", "now"]


async def test_an_agent_that_moved_to_the_entry_host_is_read_there(tmp_path: Path) -> None:
    workspace = tmp_path.resolve()
    _ = (workspace / "clip.mp4").write_bytes(_FILE)
    async with _endpoint(
        {"before": "file_placement_changed"}, here="arrives", workspace=workspace
    ) as (endpoint, peers):
        assert await _read(endpoint) == (200, _FILE)
        assert peers.asked == ["before", "here"]


async def test_an_agent_that_left_and_is_nowhere_is_refused_to_browser_and_peer() -> None:
    async with _endpoint({}, here="left") as (endpoint, _):
        assert await _read(endpoint) == (409, b'{"code": "file_placement_changed"}')
        request = {"ingress": "peer", "read": {"agent": str(AGENT), "path": "clip.mp4"}}
        status, body, *_ = await endpoint.receive(json.dumps(request).encode())
        assert (status, body) == (409, b'{"code": "file_placement_changed"}')


async def test_html_preview_forwards_preview_flag_and_sandbox_csp_across_peers() -> None:
    seen_bodies: list[bytes] = []
    csp = "sandbox allow-scripts; default-src 'none'; frame-ancestors 'self'"

    async def answer(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(request.content)
        headers = {
            "content-type": "text/html; charset=utf-8",
            "Content-Disposition": "inline; filename*=UTF-8''index.html",
            "Content-Security-Policy": csp,
            "ETag": '"abc-preview-v1"',
            "X-Content-Type-Options": "nosniff",
            "X-Meiva-Stream-Host": "home",
            "X-Meiva-File-Length": str(len(_FILE)),
        }
        return httpx.Response(200, headers=headers, stream=_Body("home", []))

    entry = _Here("absent", [])
    exchange = AgentMessagePeerExchange(
        lambda node: httpx.URL(f"http://{node}"), transport=httpx.MockTransport(answer)
    )
    relay = SimpleNamespace(local=entry, peer_nodes=frozenset({"home"}), exchange=exchange)
    local = LocalFileStreams(cast("HostLocalWrites", entry), {AGENT: Path()})
    endpoint = FileEndpoint(local, _nowhere, cast("UserRelay", relay))

    query = FileMediaQuery(path="index.html", preview=True)
    async with asyncio.timeout(1), endpoint.open(AGENT, query) as reply:
        assert reply.status == 200
        assert reply.content_type == "text/html; charset=utf-8"
        assert reply.headers["Content-Security-Policy"] == csp
        assert reply.headers["ETag"] == '"abc-preview-v1"'
        assert reply.headers["Content-Disposition"].startswith("inline;")
        assert b"".join([part async for part in reply.chunks]) == _FILE
    payload = cast("dict[str, object]", json.loads(seen_bodies[0]))
    read_payload = payload["read"]
    assert isinstance(read_payload, dict)
    assert read_payload["preview"] is True
