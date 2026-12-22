"""Deliver pending Inbox items to a Claude Code session and project its JSONL transcript."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from contextlib import aclosing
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
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.frames import TransportClosedError
from base.lm.harness.claude.peer import PeerMessage
from base.lm.harness.delivery import HarnessInput, ImageBlock, TextBlock

from ..bridge_attachments import combine_prompt_and_notice, stage_bridge_attachments
from ..bridge_client import BridgeClient, EventConflictError
from ..state import BridgeState, Checkpoint, NativeOpening
from .record import BRIDGE_SENDER, ClaudeRecord
from .runner import ClaudeResumeOptions, run_resume_turn
from .session_socket import post_message
from .sessions import (
    ClaudeSessionRecord,
    cwd_from_transcript,
    extract_session_status,
    find_claude_transcript,
    live_session_owners,
)

_log = logging.getLogger(__name__)
_EVENT_BATCH = 25
_SWEEP_INTERVAL = 3

ResumeTurnFn = Callable[
    [ClaudeResumeOptions, Path, HarnessInput, Callable[[], Awaitable[None]], Callable[[], None]],
    Awaitable[None],
]
PostFn = Callable[[Path, PeerMessage], Awaitable[None]]
_Process = tuple[int, int | None]


async def _default_run_turn(
    options: ClaudeResumeOptions,
    cwd: Path,
    harness_input: HarnessInput,
    on_admitted: Callable[[], Awaitable[None]],
    on_activity: Callable[[], None],
) -> None:
    await run_resume_turn(
        options,
        cwd=cwd,
        harness_input=harness_input,
        on_admitted=on_admitted,
        on_activity=on_activity,
    )


@dataclass(slots=True)
class ClaudeSender:
    """Continuous JSONL projection, and delivery to the open session or, when closed, by `--resume`."""

    bridge: BridgeClient
    state: BridgeState
    claude_home: Path
    session_id: str
    resume_options: Callable[[], ClaudeResumeOptions]
    pid_alive: Callable[[int], bool] | None = None
    clock: Callable[[], float] | None = None
    run_turn: ResumeTurnFn = _default_run_turn
    post: PostFn = post_message
    _record: ClaudeRecord | None = field(default=None, init=False)
    _active_turn: asyncio.Task[None] | None = field(default=None, init=False)
    _posted: dict[str, _Process | None] = field(default_factory=dict, init=False)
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

    def _turn_running(self) -> bool:
        return self._active_turn is not None and not self._active_turn.done()

    def _ensure_record(self, transcript: Path | None) -> ClaudeRecord | None:
        if transcript is None:
            return None
        if self._record is None or self._record.path != transcript:
            self._record = ClaudeRecord(transcript, session_id=self.session_id, clock=self.clock)
        return self._record

    def _resolve_cwd(
        self, owners: tuple[ClaudeSessionRecord, ...], transcript: Path | None
    ) -> Path | None:
        if self._record is not None and self._record.last_cwd is not None:
            return self._record.last_cwd
        for owner in owners:
            if owner.cwd is not None:
                return owner.cwd
        if transcript is not None:
            return cwd_from_transcript(transcript)
        return None

    async def _flush_events(self) -> None:
        events = self.state.pending(_EVENT_BATCH)
        while events:
            try:
                watermark = await self.bridge.events(events)
            except EventConflictError as error:
                self.state.rebase(error.watermark)
                if self._record is not None:
                    self._record.reset()
                self._last_background = None
                self._last_model = None
                return
            if not events[-1].seq <= watermark <= self.state.checkpoint().seq:
                raise ValueError("Host returned a watermark outside the Bridge outbox")
            self.state.release(watermark)
            events = self.state.pending(_EVENT_BATCH)

    async def _read_record(
        self, record: ClaudeRecord | None, point: Checkpoint
    ) -> tuple[Checkpoint, list[BridgePayload], list[NativeOpening]]:
        if record is None:
            return point, [], []
        wire_map = {key_uuid(key): key for key in self.state.unresolved_native_keys()}
        try:
            return await asyncio.to_thread(record.read, point, match_wire_id=wire_map.get)
        except FileNotFoundError:
            return point, [], []

    def _append_status_if_changed(
        self,
        status: AttachedRunStatus,
        point_seq: int,
        next_point: Checkpoint,
        payloads: list[BridgePayload],
        *,
        record: ClaudeRecord | None,
        session_active: bool,
        hinted: int | None,
    ) -> Checkpoint:
        items = (
            ()
            if record is None or status == "unavailable"
            else record.background_items(session_active=session_active)
        )
        resync = self._resync_status or (hinted is not None and hinted != point_seq)
        self._resync_status = False
        model_pair = (record.last_model, record.last_effort) if record is not None else (None, None)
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
                    model=model_pair[0],
                    reasoning_effort=model_pair[1],
                )
            )
            next_point = replace(next_point, status=status)
            self._last_background = items
            self._last_model = model_pair
        return next_point

    async def publish_projection(
        self,
        record: ClaudeRecord | None,
        status: AttachedRunStatus,
        *,
        session_active: bool,
    ) -> None:
        await self._flush_events()
        point = self.state.checkpoint()
        next_point, payloads, openings = await self._read_record(record, point)
        hinted, self._hint_watermark = self._hint_watermark, None
        next_point = self._append_status_if_changed(
            status,
            point.seq,
            next_point,
            payloads,
            record=record,
            session_active=session_active,
            hinted=hinted,
        )
        if payloads or openings or next_point != point:
            self.state.stage(next_point, payloads, openings)
        await self._flush_events()

    async def _ack_item(self, item: BridgeInboxItem, key: str) -> None:
        self.state.admitted(item.operation_id)
        await self.bridge.ack(
            item, AdmissionReceipt(provider=self.bridge.binding.provider, native_key=key)
        )
        self.state.acknowledge(item.operation_id)

    async def _build_prompt(
        self, item: BridgeInboxItem, *, inline_images: bool
    ) -> tuple[str, tuple[ImageBlock, ...]] | None:
        if not item.attachments:
            return item.content, ()
        try:
            prepared = await stage_bridge_attachments(
                self.bridge,
                item,
                uploads_dir=self.state.database.parent / "uploads",
                allow_inline_images=inline_images,
            )
        except (OSError, RuntimeError, TimeoutError, ValueError, httpx.TransportError) as error:
            _log.warning(
                "Failed to stage attachments for inbox %d (%s)",
                item.inbox_id,
                type(error).__name__,
            )
            return None
        text = combine_prompt_and_notice(item.content, prepared.notice_text)
        return text, prepared.image_blocks()

    async def _build_input(self, item: BridgeInboxItem, key: str) -> HarnessInput | None:
        prompt = await self._build_prompt(item, inline_images=True)
        if prompt is None:
            return None
        text, images = prompt
        blocks = (TextBlock(text), *images) if text or not images else images
        return HarnessInput(key=key, blocks=blocks)

    # meiva:note
    # An open session gets each message once per process: the socket answers nothing, and the message may wait
    # there for a long tool call to end. The transcript row that carries its id is the only receipt. A
    # process that ends without that row never took the message, so the next one gets it again under the same id.
    async def _post_to_open_session(
        self, item: BridgeInboxItem, key: str, owners: tuple[ClaudeSessionRecord, ...]
    ) -> None:
        operation = item.operation_id
        if self._posted.get(operation) in {(owner.pid, owner.started_at_ms) for owner in owners}:
            return
        owner = next((owner for owner in owners if owner.inbox_socket is not None), None)
        if owner is None or owner.inbox_socket is None:
            return
        prompt = await self._build_prompt(item, inline_images=False)
        if prompt is None:
            return
        if self.state.attempt(operation) is None:
            self.state.start_attempt(operation, key)
        first_try = operation not in self._posted
        self._posted[operation] = None
        message = PeerMessage(message_id=key_uuid(key), sender=BRIDGE_SENDER, body=prompt[0])
        try:
            await self.post(owner.inbox_socket, message)
        except OSError as error:
            _log.log(
                logging.WARNING if first_try else logging.DEBUG,
                "Claude Code PID %d did not accept inbox %d (%s)",
                owner.pid,
                item.inbox_id,
                type(error).__name__,
            )
            return
        self._posted[operation] = (owner.pid, owner.started_at_ms)
        _log.info("Sent inbox %d to Claude Code PID %d", item.inbox_id, owner.pid)

    async def _launch_turn(
        self,
        item: BridgeInboxItem,
        key: str,
        cwd: Path,
        harness_input: HarnessInput,
        wake: asyncio.Event,
    ) -> None:
        options = self.resume_options()

        async def on_admitted() -> None:
            await self._ack_item(item, key)
            wake.set()

        try:
            await self.run_turn(options, cwd, harness_input, on_admitted, wake.set)
        except (
            OSError,
            RuntimeError,
            TimeoutError,
            ValueError,
            TransportClosedError,
            httpx.TransportError,
        ) as error:
            _log.warning(
                "Claude resume turn for inbox %d ended before clean completion (%s)",
                item.inbox_id,
                type(error).__name__,
            )
        finally:
            wake.set()

    async def _reconcile_or_start(
        self,
        item: BridgeInboxItem,
        *,
        owners: tuple[ClaudeSessionRecord, ...],
        cwd: Path | None,
        record: ClaudeRecord | None,
        wake: asyncio.Event,
        tasks: asyncio.TaskGroup,
    ) -> bool:
        operation = item.operation_id
        prior = self.state.attempt(operation)
        key = self._native_key(item)
        if prior is not None:
            key, admitted = prior
            observed: frozenset[str] = (
                record.observed_keys((key,)) if record is not None else frozenset()
            )
            if admitted or key in observed:
                await self._ack_item(item, key)
                _ = self._posted.pop(operation, None)
                return True
        if self._turn_running():
            return False
        if owners:
            await self._post_to_open_session(item, key, owners)
            return False
        if cwd is None or (prior is not None and operation not in self._posted):
            return False
        harness_input = await self._build_input(item, key)
        if harness_input is None:
            return False
        if prior is None:
            self.state.start_attempt(operation, key)
        _ = self._posted.pop(operation, None)
        self._active_turn = tasks.create_task(
            self._launch_turn(item, key, cwd, harness_input, wake)
        )
        return False

    async def sweep(
        self,
        *,
        owners: tuple[ClaudeSessionRecord, ...],
        cwd: Path | None,
        record: ClaudeRecord | None,
        wake: asyncio.Event,
        tasks: asyncio.TaskGroup,
    ) -> None:
        cursor = 0
        while True:
            page = await self.bridge.pull(cursor)
            for item in page.items:
                if item.inbox_id <= cursor:
                    raise ValueError("Bridge inbox page is out of order")
                if not await self._reconcile_or_start(
                    item, owners=owners, cwd=cwd, record=record, wake=wake, tasks=tasks
                ):
                    return
                cursor = item.inbox_id
            if page.next_cursor is None:
                return
            if page.next_cursor != cursor:
                raise ValueError("Bridge inbox cursor does not identify the last item")

    async def cycle(self, wake: asyncio.Event, *, tasks: asyncio.TaskGroup) -> None:
        if self._active_turn is not None and self._active_turn.done():
            _ = self._active_turn.exception() if not self._active_turn.cancelled() else None
            self._active_turn = None
        owners = live_session_owners(
            self.session_id, claude_home=self.claude_home, pid_alive=self.pid_alive
        )
        transcript = find_claude_transcript(self.session_id, claude_home=self.claude_home)
        has_transcript = transcript is not None and transcript.is_file()
        record = self._ensure_record(transcript if has_transcript else None)
        turn_running = self._turn_running()
        status = extract_session_status(
            owners, has_transcript=has_transcript, turn_running=turn_running
        )
        session_active = bool(owners) or turn_running
        await self.publish_projection(record, status, session_active=session_active)
        if status != "unavailable":
            cwd = self._resolve_cwd(owners, transcript if has_transcript else None)
            await self.sweep(owners=owners, cwd=cwd, record=record, wake=wake, tasks=tasks)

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

    async def _serve(self, wake: asyncio.Event, *, tasks: asyncio.TaskGroup) -> None:
        try:
            while True:
                wake.clear()
                try:
                    await self.cycle(wake, tasks=tasks)
                except httpx.TransportError as error:
                    _log.debug("Bridge Host connection unavailable (%s)", type(error).__name__)
                try:
                    _ = await asyncio.wait_for(wake.wait(), timeout=_SWEEP_INTERVAL)
                except TimeoutError:
                    continue
        finally:
            if self._active_turn is not None and not self._active_turn.done():
                _ = self._active_turn.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._active_turn

    async def run(self) -> None:
        wake = asyncio.Event()
        async with asyncio.TaskGroup() as tasks:
            watch = tasks.create_task(self._watch(wake))
            try:
                await self._serve(wake, tasks=tasks)
            finally:
                _ = watch.cancel()
