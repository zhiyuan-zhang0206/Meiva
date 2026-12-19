"""Intake fence for a draining Agent Host: no new turn claims, wait for running turns."""

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Final

from base.daemon.http_transport import RouteHandler
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

HOST_QUIESCE_PATH: Final[str] = "/host-local/quiesce"
_MAX_WAIT_S: Final[float] = 300.0


class QuiesceGate:
    def __init__(self, now: Callable[[], datetime]) -> None:
        self.ready_at: datetime = now()
        self._now = now
        self.quiesce_started_at: datetime | None = None
        self.updating = asyncio.Event()
        self._changed = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    def is_quiescing(self) -> bool:
        return self.quiesce_started_at is not None

    def begin(self) -> datetime:
        if self.quiesce_started_at is None:
            self.quiesce_started_at = self._now()
        return self.quiesce_started_at

    def shutdown(self, cancel_turns: Callable[[], None]) -> None:
        _ = self.begin()
        cancel_turns()

    def notify_turn_finished(self) -> None:
        loop = self._loop
        if loop is None:
            self._changed.set()
        else:
            _ = loop.call_soon_threadsafe(self._changed.set)

    async def wait_drained(self, running_count: Callable[[], int], timeout_s: float) -> bool:
        self._loop = asyncio.get_running_loop()
        deadline = self._loop.time() + timeout_s
        while running_count() > 0:
            remaining = deadline - self._loop.time()
            if remaining <= 0:
                return False
            self._changed.clear()
            if running_count() == 0:
                break
            try:
                _ = await asyncio.wait_for(self._changed.wait(), remaining)
            except TimeoutError:
                return running_count() == 0
        return True


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def quiesce_route(gate: QuiesceGate, running_count: Callable[[], int]) -> RouteHandler:
    async def handle(body: bytes) -> tuple[int, bytes, str]:
        request: object
        try:
            request = object_of(json.loads, body) if body.strip() else {}
        except ValueError:
            request = None
        if not is_object_dict(request):
            return 400, b'{"error":"invalid quiesce request"}', "application/json"
        status_only = request.get("status_only") is True
        timeout = request.get("timeout_s", 0.0)
        seconds = 0.0
        if not isinstance(timeout, bool) and isinstance(timeout, int | float):
            seconds = float(timeout)
        wait_s = max(0.0, min(seconds, _MAX_WAIT_S))
        if not status_only:
            was_quiescing = gate.is_quiescing()
            _ = gate.begin()
            if not was_quiescing:
                gate.updating.set()
            _ = await gate.wait_drained(running_count, wait_s)
        payload = {
            "ok": True,
            "quiescing": gate.is_quiescing(),
            "drained": running_count() == 0,
            "running_turns": running_count(),
            "ready_at": _iso(gate.ready_at),
            "quiesce_started_at": _iso(gate.quiesce_started_at),
        }
        return 200, json.dumps(payload).encode(), "application/json"

    return handle
