"""An open conversation that another Host streams, when that stream is cut."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import cast
from uuid import UUID

import httpx
import pytest

from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.conversation import (
    LocalConversation,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.user.conversation import ConversationEndpoint
from meiva_meta_harness.fleet.user.user_relay import UserRelay

_FRAME = b"data: {}\n\n"


@dataclass
class _Cut(httpx.AsyncByteStream):
    error: httpx.TransportError

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield _FRAME
        raise self.error


async def _same(agent: UUID) -> UUID:
    return agent


def _elsewhere(_agent: UUID) -> bool:
    return False


@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout("the peer fell asleep"),
        httpx.ReadError("connection reset"),
        httpx.RemoteProtocolError("incomplete chunked read"),
    ],
)
async def test_a_reader_sees_a_cut_stream_as_a_lost_connection(error: httpx.TransportError) -> None:
    """The browser listener ends a page's stream on `ConnectionError`, and fails on others."""

    async def home(_request: httpx.Request) -> httpx.Response:
        headers = {
            "content-type": "text/event-stream",
            "X-Meiva-Stream-Host": "home",
            "X-Meiva-Stream-Agent": str(AGENT),
        }
        return httpx.Response(200, headers=headers, stream=_Cut(error))

    relay = SimpleNamespace(
        local=SimpleNamespace(hosted_here=_elsewhere),
        directory=object(),
        exchange=AgentMessagePeerExchange(
            lambda node: httpx.URL(f"http://{node}"), transport=httpx.MockTransport(home)
        ),
        peer_nodes=frozenset({"home"}),
    )
    local = SimpleNamespace(host="here", agent=_same)
    endpoint = ConversationEndpoint(cast("UserRelay", relay), cast("LocalConversation", local))
    async with endpoint.open(AGENT, hint="home") as frames:
        assert await anext(frames) == _FRAME
        with pytest.raises(ConnectionError, match=type(error).__name__):
            _ = await anext(frames)
