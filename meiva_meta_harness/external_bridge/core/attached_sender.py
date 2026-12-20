"""Deliver the owning Host's pending inbox and publish observed Cascade state."""

import asyncio
import fcntl
import logging
from collections.abc import Awaitable, Callable, Generator
from contextlib import aclosing, contextmanager
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path

import httpx

from base.api_contracts.external_bridge.wire import AdmissionReceipt, BridgeInboxItem, BridgeStatus
from base.api_contracts.harness.values import AttachedRunStatus

from .antigravity_record import AntigravityRecord
from .bridge_client import BridgeClient, EventConflictError
from .state import BridgeState

_log = logging.getLogger(__name__)
_EVENT_BATCH = 25
_SWEEP_INTERVAL = 3


@contextmanager
def sender_lock(path: Path) -> Generator[None]:
    with path.open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@dataclass(slots=True)
class AttachedSender:
    bridge: BridgeClient
    state: BridgeState
    record: AntigravityRecord
    send: Callable[[str, str], Awaitable[None]]
    observe: Callable[[], Awaitable[tuple[AttachedRunStatus, frozenset[str]]]]
    _hint_watermark: int | None = field(default=None, init=False)

    def _native_key(self, item: BridgeInboxItem) -> str:
        scope = self.bridge.binding
        return sha256(
            "\0".join(
                (scope.provider, scope.native_session_id, scope.binding_id, item.operation_id)
            ).encode()
        ).hexdigest()[:32]

    async def _submit(self, item: BridgeInboxItem, observed_keys: frozenset[str]) -> bool:
        operation = item.operation_id
        prior = self.state.attempt(operation)
        if prior is None:
            key = self._native_key(item)
            self.state.start_attempt(operation, key)
            try:
                await self.send(item.content, key)
            except (OSError, RuntimeError, TimeoutError, httpx.TransportError) as error:
                _log.warning(
                    "Awaiting native admission evidence for inbox %d (%s)",
                    item.inbox_id,
                    type(error).__name__,
                )
                return False
        else:
            key, admitted = prior
            if not admitted and key not in observed_keys:
                return False
        self.state.admitted(operation)
        await self.bridge.ack(
            item, AdmissionReceipt(provider=self.bridge.binding.provider, native_key=key)
        )
        self.state.acknowledge(operation)
        return True

    async def sweep(self, observed_keys: frozenset[str]) -> None:
        cursor = 0
        while True:
            page = await self.bridge.pull(cursor)
            for item in page.items:
                if item.inbox_id <= cursor:
                    raise ValueError("Bridge inbox page is out of order")
                if not await self._submit(item, observed_keys):
                    return
                cursor = item.inbox_id
            if page.next_cursor is None:
                return
            if page.next_cursor != cursor:
                raise ValueError("Bridge inbox cursor does not identify the last item")

    async def _flush_events(self) -> None:
        events = self.state.pending(_EVENT_BATCH)
        while events:
            try:
                watermark = await self.bridge.events(events)
            except EventConflictError as error:
                self.state.rebase(error.watermark)
                self.record.reset()
                return
            if not events[-1].seq <= watermark <= self.state.checkpoint().seq:
                raise ValueError("Host returned a watermark outside the Bridge outbox")
            self.state.release(watermark)
            events = self.state.pending(_EVENT_BATCH)

    async def publish_projection(self, status: AttachedRunStatus) -> None:
        await self._flush_events()
        point = self.state.checkpoint()
        try:
            next_point, payloads, openings = await asyncio.to_thread(self.record.read, point)
        except FileNotFoundError:
            next_point, payloads, openings = point, [], []
        hinted, self._hint_watermark = self._hint_watermark, None
        if status != next_point.status or (hinted is not None and hinted != point.seq):
            payloads.append(BridgeStatus(status=status))
            next_point = replace(next_point, status=status)
        if payloads or openings or next_point != point:
            self.state.stage(next_point, payloads, openings)
        await self._flush_events()

    async def _watch(self, wake: asyncio.Event) -> None:
        while True:
            try:
                async with aclosing(self.bridge.hints()) as hints:
                    async for hint in hints:
                        self._hint_watermark = hint.event_watermark
                        wake.set()
            except httpx.TransportError as error:
                _log.debug("Bridge Host connection unavailable (%s)", type(error).__name__)
            await asyncio.sleep(1)

    async def _serve(self, wake: asyncio.Event) -> None:
        while True:
            wake.clear()
            try:
                status, keys = await self.observe()
                await self.publish_projection(status)
                if status != "unavailable":
                    await self.sweep(keys)
            except httpx.TransportError as error:
                _log.debug("Bridge Host connection unavailable (%s)", type(error).__name__)
            try:
                _ = await asyncio.wait_for(wake.wait(), timeout=_SWEEP_INTERVAL)
            except TimeoutError:
                continue

    async def run(self) -> None:
        wake = asyncio.Event()
        async with asyncio.TaskGroup() as tasks:
            _ = tasks.create_task(self._watch(wake))
            await self._serve(wake)
