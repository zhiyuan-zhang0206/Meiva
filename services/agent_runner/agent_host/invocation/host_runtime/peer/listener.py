from __future__ import annotations

import asyncio
import errno
import logging
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from base.daemon.health import start_health_server, stop_health_server
from base.daemon.http_transport import RouteHandler, ServedRoute
from base.native_process.loaded_commit import LoadedCommit

from ..config import PeerConfig

_log = logging.getLogger(__name__)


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
    routes: tuple[PeerRoute | StreamPeerRoute | None, ...],
    *,
    poll_s: float,
    cluster_token_digest: str | None = None,
) -> None:
    handlers, limits = _peer_route_table(routes)
    auth_digests = None if cluster_token_digest is None else frozenset({cluster_token_digest})
    waiting_for_interface = False
    while not stop.is_set():
        try:
            server = await start_health_server(
                "host_peer",
                config.port,
                home=home,
                image=image,
                host=config.host,
                extra_routes=handlers,
                body_limits=limits,
                auth_digests=auth_digests,
            )
        except OSError as exc:
            # meiva:link services/agent_runner/agent_host/lifecycle/docs/host-local.md
            if exc.errno not in {None, errno.EADDRNOTAVAIL}:
                raise
            if not waiting_for_interface:
                _log.warning("Peer listener is waiting for its configured interface")
                waiting_for_interface = True
            with suppress(TimeoutError):
                _ = await asyncio.wait_for(stop.wait(), timeout=poll_s)
        else:
            try:
                _ = await stop.wait()
            finally:
                await stop_health_server(server)
            return
