"""Intake fence for a draining Agent Host: no new turn claims, wait for running turns."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Final

from pydantic import ValidationError

from base.daemon.http_transport import RouteHandler
from meiva_meta_harness.host.net.peer_exchange import (
    HostQuiesceReply,
    HostQuiesceRequest,
    PeerErrorReply,
)

_MAX_WAIT_S: Final[float] = 300.0
_JSON: Final[str] = "application/json"


class QuiesceGate:
    def __init__(self, now: Callable[[], datetime]) -> None:
        self.ready_at: datetime = now()
        self._now = now
        self.quiesce_started_at: datetime | None = None
        # Wakes the delivery lanes: each closes its idle session, and nothing else tells them.
        self.wake_lanes: Callable[[], None] = lambda: None
        self.updating = asyncio.Event()
        self._changed = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    def is_quiescing(self) -> bool:
        return self.quiesce_started_at is not None

    def begin(self) -> datetime:
        if self.quiesce_started_at is None:
            self.quiesce_started_at = self._now()
            self.wake_lanes()
        return self.quiesce_started_at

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
        try:
            request = HostQuiesceRequest.model_validate_json(body)
        except ValidationError:
            return (
                400,
                PeerErrorReply(error="invalid quiesce request").model_dump_json().encode(),
                _JSON,
            )
        if not request.status_only:
            was_quiescing = gate.is_quiescing()
            _ = gate.begin()
            if not was_quiescing:
                gate.updating.set()
            _ = await gate.wait_drained(running_count, min(request.timeout_s, _MAX_WAIT_S))
        reply = HostQuiesceReply(
            ok=True,
            quiescing=gate.is_quiescing(),
            drained=running_count() == 0,
            running_turns=running_count(),
            ready_at=_iso(gate.ready_at),
            quiesce_started_at=_iso(gate.quiesce_started_at),
        )
        return 200, reply.model_dump_json().encode(), _JSON

    return handle
