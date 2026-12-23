import asyncio
import logging
import re
from dataclasses import dataclass

import httpx
import pytest

from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.ask import ask_all

_BEARER = "test-bearer-secret"


@dataclass(frozen=True)
class _Snapshot:
    node: str


def _decode(raw: bytes) -> _Snapshot:
    return _Snapshot(raw.decode())


async def _answer(request: httpx.Request) -> httpx.Response:
    node = request.url.host
    if node == "slow":
        await asyncio.sleep(60)
    if node == "down":
        raise httpx.ConnectError(f"refused {request.url} {_BEARER}", request=request)
    if node == "failing":
        return httpx.Response(503, text=f"reply body {_BEARER}")
    return httpx.Response(200, text="other" if node == "impostor" else node)


async def test_every_unanswered_peer_is_warned_with_its_name_elapsed_time_and_reason(
    caplog: pytest.LogCaptureFixture,
) -> None:
    nodes = frozenset({"slow", "down", "failing", "impostor", "healthy"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(_answer)) as client:
        exchange = AgentMessagePeerExchange(
            client, lambda node: httpx.URL(f"http://{node}"), bearer_token=_BEARER
        )
        with caplog.at_level(logging.DEBUG, logger="meiva_meta_harness.fleet.ask"):
            read = await ask_all(
                exchange, nodes, "/peer/roster", b"{}", _decode, limit=1024, timeout=0.5
            )

    assert list(read.replies) == ["healthy"]
    assert read.unavailable_hosts == ("down", "failing", "impostor", "slow")
    assert {record.levelno for record in caplog.records} == {logging.WARNING}
    logged: dict[str, tuple[float, str]] = {}
    for message in caplog.messages:
        matched = re.fullmatch(
            r"Peer (\w+) read /peer/roster failed after (\d+\.\d\d)s: (.+)", message
        )
        assert matched, message
        logged[matched[1]] = (float(matched[2]), matched[3])
    assert {node: reason for node, (_, reason) in logged.items()} == {
        "down": "PeerUnreachableError (ConnectError)",
        "failing": "PeerHTTPStatusError 503",
        "impostor": "returned a different Host identity",
        "slow": "deadline exceeded",
    }
    assert logged["slow"][0] >= 0.5
    assert _BEARER not in caplog.text
