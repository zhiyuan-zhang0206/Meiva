"""A move between two Hosts that reach each other over their peer listeners."""

import asyncio
import hashlib
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from base.daemon.http_transport import IteratorBody
from base.native_process.loaded_commit import LoadedCommit
from meiva_meta_harness.agent_host.moving.contracts import MoveLine
from meiva_meta_harness.agent_host.moving.tests.move_hosts import Machine, two_hosts
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.config import PeerConfig
from meiva_meta_harness.fleet.listener import serve_peer_listener
from meiva_meta_harness.fleet.moving import HostMoves, MoveCommand

_TOKEN = "cluster-token-0123456789abcdef0123456789"  # noqa: S105 -- a fixture value


async def _no_alias(_alias: int) -> None:
    return None


@asynccontextmanager
async def _listening(
    machine: Machine, port: int, exchange: AgentMessagePeerExchange
) -> AsyncGenerator[HostMoves]:
    moves = HostMoves(machine.source, machine.target, exchange, _no_alias)
    stop = asyncio.Event()
    serving = asyncio.create_task(
        serve_peer_listener(
            PeerConfig(port=port, endpoints={}),
            machine.home,
            LoadedCommit(source_root=machine.home, sha="a" * 40),
            stop,
            moves.peer_routes(),
            poll_s=0.05,
            cluster_token_digest=hashlib.sha256(_TOKEN.encode()).hexdigest(),
        )
    )
    try:
        yield moves
    finally:
        stop.set()
        await asyncio.wait_for(serving, timeout=5)


async def _said(moves: HostMoves, command: MoveCommand) -> list[MoveLine]:
    body = (await moves.command(command.model_dump_json().encode()))[1]
    assert isinstance(body, IteratorBody)
    replied = b"".join([chunk async for chunk in body.chunks])
    await body.close()
    return [MoveLine.model_validate_json(line) for line in replied.splitlines() if line]


async def test_a_command_on_the_target_moves_the_agent_to_it(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    ports = {"alpha": unused_tcp_port_factory(), "beta": unused_tcp_port_factory()}
    async with (
        httpx.AsyncClient(trust_env=False) as client,
        two_hosts(tmp_path) as (alpha, beta),
    ):
        exchange = AgentMessagePeerExchange(
            client,
            lambda node: httpx.URL(f"http://127.0.0.1:{ports[node]}"),
            bearer_token=_TOKEN,
        )
        _ = alpha.accept("before")
        async with (
            _listening(alpha, ports["alpha"], exchange),
            _listening(beta, ports["beta"], exchange) as on_beta,
        ):
            for port in ports.values():
                await _ready(client, port)

            said = await _said(on_beta, MoveCommand(agent=AGENT, to="beta", message="why"))

        assert said[-1] == MoveLine(done=True), said
        assert alpha.registry.entry(AGENT) is None
        assert beta.registry.entry(AGENT) is not None


async def _ready(client: httpx.AsyncClient, port: int) -> None:
    async with asyncio.timeout(5):
        while True:
            try:
                _ = await client.get(f"http://127.0.0.1:{port}/healthz")
            except httpx.TransportError:
                await asyncio.sleep(0.02)
            else:
                return
