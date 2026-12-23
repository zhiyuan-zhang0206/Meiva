"""The four ways a Host asks others: who is waited for, and how a failure reads."""

import asyncio
import random
from collections.abc import AsyncGenerator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter

from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    SilentHostsError,
    one_per_key,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.ask import ask_any, ask_owner, find_owner, require_all
from meiva_meta_harness.fleet.user.directory import PeerDirectory
from meiva_meta_harness.fleet.user.user_wire import PeerDirectoryRequest
from meiva_meta_harness.host.net.peer_exchange import (
    PeerRefusedError,
    PeerUnconfirmedError,
    PeerUnreachableError,
)

_FIELDS = TypeAdapter(dict[str, str])

type _Handle = Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]


@asynccontextmanager
async def _exchange(handle: _Handle) -> AsyncGenerator[AgentMessagePeerExchange]:
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        yield AgentMessagePeerExchange(client, lambda host: httpx.URL(f"http://{host}"))


@dataclass
class _Named:
    node: str

    @classmethod
    def parse(cls, raw: bytes) -> "_Named":
        return cls(_FIELDS.validate_json(raw)["node"])


async def test_the_first_claim_wins_without_waiting_for_a_silent_host() -> None:
    dropped: list[str] = []

    async def claim(host: str) -> str | None:
        if host == "slow":
            try:
                _ = await asyncio.Event().wait()
            finally:
                dropped.append(host)
        return host

    async with asyncio.timeout(5):
        assert await find_owner({"slow", "owner"}, claim) == "owner"
    assert dropped == ["slow"]


async def test_no_owner_is_concluded_only_when_every_host_answered() -> None:
    silent: set[str] = set()

    async def claim(host: str) -> None:
        if host in silent:
            raise ConnectionError("no answer")

    assert await find_owner({"one", "two"}, claim) is None
    silent.add("two")
    with pytest.raises(SilentHostsError, match="two") as raised:
        _ = await find_owner({"one", "two"}, claim)
    assert raised.value.hosts == ("two",)


async def test_a_directory_lookup_asks_about_one_agent_and_skips_unrelated_hosts() -> None:
    targets: list[UUID | int | None] = []
    row = {
        "agent": str(AGENT),
        "harness": "codex",
        "node": "owner",
        "display_to_user": True,
        "alias": 7,
        "label": None,
        "last_active_at": None,
    }

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "slow":
            _ = await asyncio.Event().wait()
        targets.append(PeerDirectoryRequest.model_validate_json(request.content).target)
        return httpx.Response(200, json={"node": "owner", "agents": [row]})

    async with _exchange(handle) as exchange, asyncio.timeout(3):
        directory = PeerDirectory(exchange, "here", frozenset({"here", "owner", "slow"}))
        home = await directory.locate(AGENT)

    assert home is not None and home.node == "owner"
    assert targets == [AGENT]


async def test_require_all_names_the_hosts_that_did_not_answer() -> None:
    async def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "down":
            raise httpx.ConnectError("unreachable", request=request)
        return httpx.Response(200, json={"node": request.url.host})

    async with _exchange(handle) as exchange:
        assert [
            reply.node
            for reply in await require_all(
                exchange, frozenset({"up"}), "/x", b"{}", _Named.parse, limit=100
            )
        ] == ["up"]
        with pytest.raises(SilentHostsError, match="down"):
            _ = await require_all(
                exchange, frozenset({"up", "down"}), "/x", b"{}", _Named.parse, limit=100
            )


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (httpx.ConnectError, PeerUnreachableError),
        (httpx.ConnectTimeout, PeerUnreachableError),
        (httpx.ReadTimeout, PeerUnconfirmedError),
        (httpx.RemoteProtocolError, PeerUnconfirmedError),
        (422, PeerRefusedError),
        (500, PeerUnconfirmedError),
    ],
)
async def test_a_failed_send_reads_as_one_of_three_answers_and_is_sent_once(
    failure: type[httpx.RequestError] | int, expected: type[ConnectionError]
) -> None:
    sent: list[httpx.Request] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if isinstance(failure, int):
            return httpx.Response(failure)
        raise failure("failed", request=request)

    async with _exchange(handle) as exchange:
        with pytest.raises(expected):
            _ = await ask_owner(exchange, "owner", "/x", b"{}", limit=100, timeout=4)

    assert len(sent) == 1
    # Connecting gives up before the whole exchange does.
    assert sent[0].extensions["timeout"]["connect"] < 4


async def test_ask_any_goes_on_to_the_next_host() -> None:
    asked: list[str] = []

    async def ask(host: str) -> str:
        asked.append(host)
        if len(asked) < 3:
            raise ConnectionError("no answer")
        return host

    hosts = frozenset({"a", "b", "c"})
    reply = await ask_any(hosts, ask, rng=random.SystemRandom())

    assert reply == asked[-1] and sorted(asked) == ["a", "b", "c"]


def test_one_of_two_claims_is_shown_whatever_the_order(caplog: pytest.LogCaptureFixture) -> None:
    claims = [("agent", "from one"), ("agent", "from two")]

    def shown(items: list[tuple[str, str]]) -> list[tuple[str, str]]:
        return one_per_key(items, key=lambda i: i[0], content=lambda i: i[1], what="Agent")

    assert len(shown(claims)) == 1
    assert shown(claims) == shown(claims[::-1])
    assert "Two Hosts claim the Agent agent" in caplog.text
