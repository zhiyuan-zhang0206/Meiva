"""Deliver the owning Host's pending inbox and publish observed Cascade state."""

import asyncio
import fcntl
import logging
from collections.abc import Awaitable, Callable, Generator, Mapping, Sequence
from contextlib import aclosing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from base.api_contracts.harness.values import AttachedRunStatus
from base.api_contracts.host.transport.external_bridge import (
    MAX_BRIDGE_BACKGROUND_ITEMS,
    AdmissionReceipt,
    BridgeBackgroundItem,
    BridgeInboxItem,
    BridgePayload,
    BridgeProjection,
    BridgeStatus,
)
from base.lm.harness.antigravity.rpc import AntigravityMedia
from base.native_process.background_work import BackgroundItem

from .antigravity_record import AntigravityRecord, KnownInputs
from .bridge_attachments import combine_prompt_and_notice, stage_bridge_attachments
from .bridge_client import BridgeClient

_log = logging.getLogger(__name__)
_SWEEP_INTERVAL = 3


@contextmanager
def sender_lock(path: Path) -> Generator[None]:
    with path.open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@dataclass(slots=True)
class AttachedSender:
    bridge: BridgeClient
    uploads_dir: Path
    record: AntigravityRecord
    send: Callable[[str, str], Awaitable[None]]
    observe: Callable[[], Awaitable[tuple[AttachedRunStatus, Mapping[int, str] | None]]]
    background_work: Callable[[], tuple[BackgroundItem, ...]] | None = None
    live_planner_step: Callable[[], int | None] | None = None
    send_media: Callable[[str, str, Sequence[AntigravityMedia]], Awaitable[None]] | None = None
    # Messages this process sent, and those of them that the app accepted.
    _sent: set[str] = field(default_factory=set, init=False)
    _admitted: set[str] = field(default_factory=set, init=False)
    _unsent: list[BridgePayload] = field(default_factory=list, init=False)
    # From the last read of the app's steps; None until one succeeded.
    _inputs: KnownInputs | None = field(default=None, init=False)
    _status: AttachedRunStatus | None = field(default=None, init=False)
    _items_since_status: bool = field(default=False, init=False)
    _last_background: tuple[BridgeBackgroundItem, ...] | None = field(default=None, init=False)
    _last_model: tuple[str | None, str | None] | None = field(default=None, init=False)
    _resync_status: bool = field(default=False, init=False)

    async def _send(self, item: BridgeInboxItem) -> bool:
        operation = item.operation_id
        prompt_text = item.content
        media: tuple[AntigravityMedia, ...] = ()
        if item.attachments:
            try:
                prepared = await stage_bridge_attachments(
                    self.bridge,
                    item,
                    uploads_dir=self.uploads_dir,
                    allow_inline_images=self.send_media is not None,
                )
            except (
                OSError,
                RuntimeError,
                TimeoutError,
                ValueError,
                httpx.HTTPError,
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
        self._sent.add(operation)
        try:
            if media and self.send_media is not None:
                await self.send_media(prompt_text, operation, media)
            else:
                await self.send(prompt_text, operation)
        except (OSError, RuntimeError, TimeoutError, httpx.TransportError) as error:
            _log.warning(
                "Awaiting native admission evidence for inbox %d (%s)",
                item.inbox_id,
                type(error).__name__,
            )
            return False
        self._admitted.add(operation)
        return True

    async def _submit(self, item: BridgeInboxItem, observed_keys: frozenset[str]) -> bool:
        operation = item.operation_id
        taken = operation in self._admitted or operation in observed_keys
        if not taken and (operation in self._sent or not await self._send(item)):
            return False
        await self.bridge.ack(
            item,
            AdmissionReceipt(provider=self.bridge.binding.provider, native_key=operation),
        )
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

    async def _project_record(self) -> None:
        while True:
            step = self.live_planner_step() if self.live_planner_step is not None else None
            try:
                payloads = await asyncio.to_thread(
                    self.record.read,
                    inputs=self._inputs or KnownInputs(),
                    live_planner_step=step,
                )
            except FileNotFoundError:
                return
            self._unsent.extend(payloads)
            if any(isinstance(payload, BridgeProjection) for payload in payloads):
                self._items_since_status = True
            await self.bridge.deliver(self._unsent)
            if self.record.at_end:
                return

    def _append_status_if_changed(self, status: AttachedRunStatus) -> None:
        work = self.background_work() if self.background_work and status != "unavailable" else ()
        items = tuple(
            BridgeBackgroundItem(
                kind=item.kind.value,
                description=item.description,
                until=item.until,
                item_id=item.item_id,
                parent_id=item.parent_id,
                started_at=item.started_at,
                scheduled_at=item.scheduled_at,
                working=item.working,
            )
            for item in work[:MAX_BRIDGE_BACKGROUND_ITEMS]
        )
        model_pair = (self.record.last_model, self.record.last_effort)
        model_changed = model_pair not in (self._last_model, (None, None))
        # A turn can begin and end between two sweeps, so the Host learns that the session
        # stopped with every batch of record items, not only when the status changes.
        settled = status != "running" and self._items_since_status
        if (
            settled
            or status != self._status
            or items != self._last_background
            or model_changed
            or self._resync_status
        ):
            working: bool | None = None if status == "unavailable" else status == "running"
            self._unsent.append(
                BridgeStatus(
                    status=status,
                    working=working,
                    background_items=list(items),
                    model=self.record.last_model,
                    reasoning_effort=self.record.last_effort,
                )
            )
            self._status = status
            self._last_background = items
            self._last_model = model_pair
            self._items_since_status = False
            self._resync_status = False

    async def publish_projection(self, status: AttachedRunStatus) -> None:
        """Send everything the record holds that the Host does not have yet, then the status."""
        await self.bridge.deliver(self._unsent)
        await self._project_record()
        self._append_status_if_changed(status)
        await self.bridge.deliver(self._unsent)

    async def _watch(self, wake: asyncio.Event) -> None:
        reconnecting = False
        while True:
            try:
                async with aclosing(self.bridge.hints()) as hints:
                    async for _hint in hints:
                        if reconnecting:
                            self._resync_status = True
                            reconnecting = False
                        wake.set()
            except httpx.TransportError as error:
                _log.debug("Bridge Host connection unavailable (%s)", type(error).__name__)
            reconnecting = True
            await asyncio.sleep(1)

    async def sync(self) -> None:
        """One pass: read the app's steps, publish the record, deliver the Inbox."""
        # Sized before the steps are read: the step of every row up to here is in that read.
        through = self.record.size()
        status, ids = await self.observe()
        if ids is not None:
            self._inputs = KnownInputs(ids, through)
        await self.publish_projection(status)
        # Without the steps a message that the app already holds would be sent again.
        if status != "unavailable" and self._inputs is not None:
            await self.sweep(frozenset(self._inputs.ids.values()))

    async def _serve(self, wake: asyncio.Event) -> None:
        while True:
            wake.clear()
            try:
                await self.sync()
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
