"""Deliver the owning Host's pending inbox and publish observed Cascade state."""

import asyncio
import fcntl
import logging
from collections.abc import Awaitable, Callable, Generator, Sequence
from contextlib import aclosing, contextmanager
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path

import httpx

from base.api_contracts.external_bridge.wire import (
    AdmissionReceipt,
    BridgeBackgroundItem,
    BridgeInboxItem,
    BridgePayload,
    BridgeProjection,
    BridgeStatus,
)
from base.api_contracts.harness.values import AttachedRunStatus
from base.lm.harness.antigravity.rpc import AgySubagentInfo, AntigravityMedia

from .antigravity_record import AntigravityRecord
from .bridge_attachments import combine_prompt_and_notice, stage_bridge_attachments
from .bridge_client import BridgeClient, EventConflictError
from .state import BridgeState, Checkpoint, NativeOpening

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
    active_subagents: Callable[[], tuple[AgySubagentInfo, ...]] | None = None
    live_planner_step: Callable[[], int | None] | None = None
    clock: Callable[[], float] | None = None
    send_media: Callable[[str, str, Sequence[AntigravityMedia]], Awaitable[None]] | None = None
    _hint_watermark: int | None = field(default=None, init=False)
    _last_background: tuple[BridgeBackgroundItem, ...] | None = field(default=None, init=False)
    _last_model: tuple[str | None, str | None] | None = field(default=None, init=False)
    _resync_status: bool = field(default=False, init=False)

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
            prompt_text = item.content
            media: tuple[AntigravityMedia, ...] = ()
            if item.attachments:
                try:
                    prepared = await stage_bridge_attachments(
                        self.bridge,
                        item,
                        uploads_dir=self.state.database.parent / "uploads",
                        allow_inline_images=self.send_media is not None,
                    )
                except (
                    OSError,
                    RuntimeError,
                    TimeoutError,
                    ValueError,
                    httpx.TransportError,
                ) as error:
                    _log.warning(
                        "Failed to stage attachments for inbox %d (%s)",
                        item.inbox_id,
                        type(error).__name__,
                    )
                    return False
                prompt_text = combine_prompt_and_notice(item.content, prepared.notice_text)
                media = tuple(
                    AntigravityMedia(
                        mime_type=image.mime_type,
                        inline_data_base64=image.data_base64,
                        display_name=image.display_name,
                    )
                    for image in prepared.inline_images
                )
            key = self._native_key(item)
            self.state.start_attempt(operation, key)
            try:
                if media and self.send_media is not None:
                    await self.send_media(prompt_text, key, media)
                else:
                    await self.send(prompt_text, key)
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
                self._last_background = None
                self._last_model = None
                return
            if not events[-1].seq <= watermark <= self.state.checkpoint().seq:
                raise ValueError("Host returned a watermark outside the Bridge outbox")
            self.state.release(watermark)
            events = self.state.pending(_EVENT_BATCH)

    def _append_status_if_changed(
        self,
        status: AttachedRunStatus,
        point_seq: int,
        next_point: Checkpoint,
        payloads: list[BridgePayload],
        *,
        hinted: int | None,
    ) -> Checkpoint:
        subagents = self.active_subagents() if self.active_subagents is not None else ()
        items = (
            ()
            if status == "unavailable"
            else self.record.background_items(
                now=self.clock() if self.clock is not None else 0.0,
                active_subagents=subagents,
            )
        )
        resync = self._resync_status or (hinted is not None and hinted != point_seq)
        self._resync_status = False
        model_pair = (self.record.last_model, self.record.last_effort)
        model_changed = model_pair not in (self._last_model, (None, None))
        # A turn can begin and end between two sweeps, so the Host learns that the session
        # stopped with every batch of record items, not only when the status changes.
        settled = status != "running" and any(isinstance(p, BridgeProjection) for p in payloads)
        if (
            settled
            or status != next_point.status
            or items != self._last_background
            or model_changed
            or resync
        ):
            working: bool | None = None if status == "unavailable" else status == "running"
            payloads.append(
                BridgeStatus(
                    status=status,
                    working=working,
                    background_items=list(items),
                    model=self.record.last_model,
                    reasoning_effort=self.record.last_effort,
                )
            )
            next_point = replace(next_point, status=status)
            self._last_background = items
            self._last_model = model_pair
        return next_point

    async def _read_record(
        self, point: Checkpoint
    ) -> tuple[Checkpoint, list[BridgePayload], list[NativeOpening]]:
        planner_step = self.live_planner_step() if self.live_planner_step is not None else None
        try:
            return await asyncio.to_thread(self.record.read, point, live_planner_step=planner_step)
        except FileNotFoundError:
            return point, [], []

    async def publish_projection(self, status: AttachedRunStatus) -> None:
        await self._flush_events()
        point = self.state.checkpoint()
        next_point, payloads, openings = await self._read_record(point)
        hinted, self._hint_watermark = self._hint_watermark, None
        next_point = self._append_status_if_changed(
            status, point.seq, next_point, payloads, hinted=hinted
        )
        if payloads or openings or next_point != point:
            self.state.stage(next_point, payloads, openings)
        await self._flush_events()

    async def _watch(self, wake: asyncio.Event) -> None:
        reconnecting = False
        while True:
            try:
                async with aclosing(self.bridge.hints()) as hints:
                    async for hint in hints:
                        if reconnecting:
                            self._resync_status = True
                            reconnecting = False
                        self._hint_watermark = hint.event_watermark
                        wake.set()
            except httpx.TransportError as error:
                _log.debug("Bridge Host connection unavailable (%s)", type(error).__name__)
            reconnecting = True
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
