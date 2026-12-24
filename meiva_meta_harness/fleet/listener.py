from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from base.daemon.health import start_health_server, stop_health_server
from base.daemon.http_transport import RouteHandler, ServedRoute
from base.native_process.loaded_commit import LoadedCommit
from meiva_meta_harness.fleet.config import PeerConfig


@dataclass(frozen=True, slots=True)
class PeerRoute:
    path: str
    handler: RouteHandler
    limit: int


@dataclass(frozen=True, slots=True)
class StreamPeerRoute:
    path: str
    handler: ServedRoute
    limit: int


def _peer_route_table(
    routes: tuple[PeerRoute | StreamPeerRoute | None, ...],
) -> tuple[dict[tuple[str, str], ServedRoute], dict[tuple[str, str], int]]:
    handlers: dict[tuple[str, str], ServedRoute] = {}
    limits: dict[tuple[str, str], int] = {}
    for entry in routes:
        if entry is None:
            continue
        _ = handlers.setdefault(("POST", entry.path), entry.handler)
        _ = limits.setdefault(("POST", entry.path), entry.limit)
    return handlers, limits


async def serve_peer_listener(
    config: PeerConfig,
    home: Path,
    image: LoadedCommit,
    stop: asyncio.Event,
    ready: Callable[[], None],
    routes: tuple[PeerRoute | StreamPeerRoute | None, ...],
    *,
    cluster_token_digest: str,
) -> None:
    """Answer other Hosts until `stop`, and call `ready` once the port is open. Raises when it
    cannot be opened, as while the interface of the private network is not there yet."""
    handlers, limits = _peer_route_table(routes)
    server = await start_health_server(
        "host_peer",
        config.port,
        home=home,
        image=image,
        host=config.host,
        extra_routes=handlers,
        body_limits=limits,
        auth_digests=frozenset({cluster_token_digest}),
    )
    try:
        ready()
        _ = await stop.wait()
    finally:
        await stop_health_server(server)
