"""Daemon HTTP endpoint — shared `/healthz` + optional daemon-specific routes.

Concurrent-loop trackers live in ``base.daemon.loop_health``.

Design:
- ``start_health_server(name, port, extra_routes=...)`` starts the
  server in the caller's asyncio loop and returns an
  ``DaemonServer``; the caller's finally block calls
  ``stop_health_server`` for cleanup
- bind ``127.0.0.1``-only; daemon RPC is strictly local
- ``/healthz`` is always present: it wraps the identity fields
  ``{"name": ..., "pid": ..., "home": ..., "started_at": ...}`` in the
  shared health envelope, including readiness, liveness, per-component progress,
  and reasons for degradation. ``Liveness`` tracks one loop; ``LivenessGroup``
  tracks concurrent loops independently and exposes their snapshots. Stale
  liveness or a degraded component flips the response to 503 so a live sibling
  cannot hide wedged work.
- ``extra_routes``: ``{("POST", "/search"): handler}`` lets a daemon
  expose its own RPCs (e.g. a ``/search`` route)
- No new dependency — uses stdlib ``asyncio.start_server`` +
  hand-written HTTP parsing
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from base.daemon import health_schema
from base.daemon.http_transport import (
    BearerRoute,
    DaemonServer,
    KeepAlive,
    ServedRoute,
    start_daemon_http,
)
from base.daemon.http_transport import RouteHandler as RouteHandler
from base.daemon.loop_health import LivenessGroup
from base.daemon.loop_health import LoopProgress as LoopProgress
from base.native_process.loaded_commit import LoadedCommit

# Re-export trackers moved to loop_health after this module crossed the 800-line ceiling.

_log = logging.getLogger("base.daemon.health")


class Liveness:
    """Main-loop heartbeat for a daemon.

    The daemon's loop calls ``beat()`` each iteration; the ``/healthz``
    handler (same asyncio loop) reports 503 once the last beat is older
    than ``timeout_s``. A daemon whose process is alive but whose loop
    has stalled on a never-returning ``await`` therefore shows up as
    "dead" to the watchdog, which respawns it — closing the gap where a
    still-scheduling event loop kept answering 200 while doing no work.

    Uses ``time.monotonic()`` so wall-clock jumps / NTP steps / laptop
    sleep do not produce false staleness.

    Set ``timeout_s`` comfortably above the loop's worst-case
    *legitimate* iteration; the watchdog's own poll cadence bounds
    detection latency regardless, so the exact value is not delicate.
    """

    def __init__(self, timeout_s: float) -> None:
        self._timeout_s = timeout_s
        self._last = time.monotonic()

    def beat(self) -> None:
        self._last = time.monotonic()

    def stale_for(self) -> float:
        return time.monotonic() - self._last

    def is_alive(self) -> bool:
        return self.stale_for() <= self._timeout_s


def _healthz_payload(
    name: str,
    pid: int,
    home: str,
    started_at: float,
    liveness: Liveness | LivenessGroup | None,
    components: list[dict[str, object]] | None = None,
    extra: dict[str, object] | None = None,
    *,
    image: LoadedCommit,
) -> tuple[int, bytes]:
    """Build the shared GET /healthz envelope, preserving daemon identity.

    ``name``/``pid``/``home`` tell this daemon apart from any other process that
    happens to hold the port. ``home`` is the daemon's ``$MEIVA_HOME``, i.e. its
    unit identity.

    ``sha`` is the commit this daemon froze at its own boot. It is answered by
    the daemon process itself, so unlike any on-disk bookmark it cannot be
    refreshed without a restart — which makes a per-daemon `curl /healthz` the
    way to tell a daemon still holding pre-rollout code from one that restarted
    onto it. The supplied immutable image keeps its own unknown SHA."""
    payload: dict[str, object] = {
        "name": name,
        "pid": pid,
        "home": home,
        "started_at": started_at,
        "sha": image.sha,
    }
    stale_for = None
    if liveness is not None:
        stale_for = round(liveness.stale_for(), 1)
        payload["stale_for"] = stale_for
        if isinstance(liveness, LivenessGroup):
            payload["loops"] = liveness.snapshot()
    if components is None:
        loop: dict[str, object] = {
            "name": "loop",
            "status": health_schema.OK if liveness is None or liveness.is_alive() else "stale",
        }
        if stale_for is not None:
            loop["stale_for"] = stale_for
        components = [loop]
    return health_schema.render(payload, components, liveness=liveness, extra=extra)


# meiva:note
# Start daemon HTTP server; return server instance (caller is responsible for close).
#
# - `name`: daemon name (used in `/healthz` response `name` field + log)
# - `port`: the daemon's port, from its `ServiceEndpoint`
# - `host`: bind interface. Default `127.0.0.1` (healthcheck / local RPC
#   only). The ops server passes `0.0.0.0` so the
#   gateway can dial it over the private network; an open port on the
#   trusted cluster's private network is the same posture as the
#   gateway's own `0.0.0.0` bind.
# - `extra_routes`: optional daemon-specific routes,
#   `{(method, path): handler}`. handler is an async
#   callable taking body bytes and returning (status, body,
#   content_type). On handler exception -> 500. Body size
#   exceeding 64 KB -> 413 (actually returned as 400 for
#   simplicity).
# - `home`: the unit home this daemon serves, handed in by its process entry — the
#   same `$MEIVA_HOME` the entry booted with, so the payload cannot name a home
#   this process did not start under, and no read of the ambient home happens here.
# - `liveness`: optional main-loop heartbeat or concurrent-loop group; when
#   it is not alive, `/healthz` returns 503 instead of 200. Groups also expose per-loop
#   progress snapshots in the response.
# - `components`: optional per-component health state. A callable is evaluated
#   for each request, so a daemon can report fresh worker progress without
#   sharing mutable response state with this server.
# - `extra`: optional non-component health fields. As with `components`, a
#   callable is evaluated on each request.
# - `image`: immutable code image captured by the process entry point.
#   The handler retains this object; a missing SHA stays unknown.
# - `auth_digests`: when set, every `extra_routes` request must carry
#   `Authorization: Bearer <token>` whose SHA-256 is one of
#   `auth_digests`, or it gets 401. `/healthz` stays unauthenticated
#   (the watchdog probes it locally and it leaks no secret). The ops
#   server passes the digests of its write generation's machine API
#   tokens when its API is authenticated, so a LAN peer cannot drive
#   /ops without one; the server compares digests only.
# - `keep_alive`: when set, a client may reuse one connection for several requests
#   (HTTP/1.1 keep-alive). Unset, every response carries `Connection: close`, which
#   is what the one-shot loopback probes of `/healthz` expect. The ops server sets it
#   so the gateway's repeated `Range` reads of one file share a connection.
async def start_health_server(
    name: str,
    port: int,
    *,
    home: Path,
    host: str = "127.0.0.1",
    extra_routes: Mapping[tuple[str, str], ServedRoute] | None = None,
    bearer_routes: Mapping[tuple[str, str], BearerRoute] | None = None,
    body_limits: Mapping[tuple[str, str], int] | None = None,
    body_slots: Mapping[tuple[str, str], asyncio.Semaphore] | None = None,
    liveness: Liveness | LivenessGroup | None = None,
    components: list[dict[str, object]] | Callable[[], list[dict[str, object]]] | None = None,
    extra: dict[str, object] | Callable[[], dict[str, object]] | None = None,
    auth_digests: frozenset[str] | None = None,
    image: LoadedCommit,
    keep_alive: KeepAlive | None = None,
    gzip_routes: frozenset[tuple[str, str]] = frozenset(),
) -> DaemonServer:
    started_at = time.time()
    pid = os.getpid()
    # meiva:note
    # The home the payload states is the one the entry handed in, read once at bind time:
    # resolving it per request would mkdir on every call.
    home_text = str(home)

    def health_response() -> tuple[int, bytes]:
        current_components = components() if callable(components) else components
        current_extra = extra() if callable(extra) else extra
        return _healthz_payload(
            name,
            pid,
            home_text,
            started_at,
            liveness,
            current_components,
            current_extra,
            image=image,
        )

    return await start_daemon_http(
        host=host,
        port=port,
        health_response=health_response,
        extra_routes=extra_routes,
        bearer_routes=bearer_routes,
        body_limits=body_limits,
        body_slots=body_slots,
        auth_digests=auth_digests,
        keep_alive=keep_alive,
        gzip_routes=gzip_routes,
    )


async def stop_health_server(server: DaemonServer) -> None:
    """Close health server (idempotent + does not raise). Called in daemon finally."""
    server.close()
    # Runs in the daemon's `finally`: a failed wait must not abort the rest of cleanup.
    try:
        await server.wait_closed()
    except Exception:
        _log.warning("[health] health server wait_closed failed; shutdown continues", exc_info=True)
