"""What one Host may ask of another for the Agent list, through the listener."""

import asyncio
import secrets
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from uuid import UUID

import httpx

from base.native_process.loaded_commit import LoadedCommit
from meiva_meta_harness.agent_host.invocation.host_runtime.config import digest_local_token
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.config import PeerConfig
from meiva_meta_harness.fleet.listener import serve_peer_listener
from meiva_meta_harness.fleet.user.roster_feed import RosterFeed
from meiva_meta_harness.fleet.user.roster_stream import (
    ROSTER_STREAM_PEER_PATH,
    PeerRosterRequest,
    RosterStreams,
)

_BEARER = secrets.token_hex(16)


def _known(_host: str) -> bool:
    return True


class _QuietFeed:
    """The rows of a Host that has read none yet."""

    api = SimpleNamespace(node="far", writes=SimpleNamespace(is_known_host=_known))
    part = None

    def watch(
        self, _focuses: object, _changed: asyncio.Event, *, keep_hidden: frozenset[UUID]
    ) -> Callable[[], None]:
        assert len(keep_hidden) == 500
        return lambda: None


async def test_a_list_with_many_hidden_ancestors_is_not_refused(
    unused_tcp_port_factory: Callable[[], int], tmp_path: Path
) -> None:
    port = unused_tcp_port_factory()
    streams = RosterStreams(cast("RosterFeed", _QuietFeed()), None, lambda: None, heartbeat_s=0.01)
    stop, ready = asyncio.Event(), asyncio.Event()
    listener = asyncio.create_task(
        serve_peer_listener(
            PeerConfig(port=port, endpoints={}),
            tmp_path,
            LoadedCommit(source_root=Path(), sha="a" * 40),
            stop,
            ready.set,
            (streams.route(),),
            cluster_token_digest=digest_local_token(_BEARER),
        )
    )
    request = PeerRosterRequest(
        ingress="here",
        focuses=(),
        ancestors=tuple(UUID(int=AGENT.int + number) for number in range(500)),
    )
    exchange = AgentMessagePeerExchange(
        lambda _node: httpx.URL(f"http://127.0.0.1:{port}"), bearer_token=_BEARER
    )
    try:
        async with asyncio.timeout(5):
            _ = await ready.wait()
            async with await exchange.stream_peer(
                "far", ROSTER_STREAM_PEER_PATH, request.model_dump_json().encode()
            ) as response:
                assert await anext(response.aiter_lines()) == 'data: {"type":"ping"}'
    finally:
        stop.set()
        await listener
