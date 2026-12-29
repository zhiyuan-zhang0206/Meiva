"""Deliver pending Inbox items to a Claude Code session and project its JSONL transcript."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import tzinfo
from pathlib import Path

import httpx

from base.api_contracts.harness.values import AttachedRunStatus
from base.api_contracts.host.transport.external_bridge import (
    AdmissionReceipt,
    BridgeBackgroundItem,
    BridgeInboxItem,
    BridgePayload,
    BridgeProjection,
    BridgeStatus,
)
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.frames import TransportClosedError
from base.lm.harness.claude.peer import PeerMessage
from base.lm.harness.delivery import HarnessInput, ImageBlock, TextBlock

from ..bridge_attachments import combine_prompt_and_notice, stage_bridge_attachments
from ..bridge_client import BridgeClient
from .processes import held_task_outputs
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
    uploads_dir: Path
    claude_home: Path
    session_id: str
    resume_options: Callable[[], ClaudeResumeOptions]
    bridge_pid: int  # a resumed CLI runs as its child
    pid_alive: Callable[[int], bool] | None = None
    clock: Callable[[], float] | None = None
    cron_zone: tzinfo | None = None  # the zone the CLI evaluates cron expressions in
    run_turn: ResumeTurnFn = _default_run_turn
    post: PostFn = post_message
    _record: ClaudeRecord | None = field(default=None, init=False)
    _active_turn: asyncio.Task[None] | None = field(default=None, init=False)
    _posted: dict[str, _Process | None] = field(default_factory=dict, init=False)
    # Messages this process already resumed the session with.
    _resumed: set[str] = field(default_factory=set, init=False)
    _cli_missing: bool = field(default=False, init=False)
    _unsent: list[BridgePayload] = field(default_factory=list, init=False)
    _status: AttachedRunStatus | None = field(default=None, init=False)
    _items_since_status: bool = field(default=False, init=False)
    _last_background: tuple[BridgeBackgroundItem, ...] | None = field(default=None, init=False)
    _last_model: tuple[str | None, str | None] | None = field(default=None, init=False)
    _resync_status: bool = field(default=False, init=False)

    def _turn_running(self) -> bool:
        return self._active_turn is not None and not self._active_turn.done()

    def _ensure_record(self, transcript: Path | None) -> ClaudeRecord | None:
        if transcript is None:
            return None
        if self._record is None or self._record.path != transcript:
            self._record = ClaudeRecord(
                transcript,
                session_id=self.session_id,
                clock=self.clock,
                cron_zone=self.cron_zone,
            )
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

    async def _project_record(self, record: ClaudeRecord) -> None:
        while True:
            try:
                payloads = await asyncio.to_thread(record.read)
            except FileNotFoundError:
                return
            self._unsent.extend(payloads)
            if any(isinstance(payload, BridgeProjection) for payload in payloads):
                self._items_since_status = True
            await self.bridge.deliver(self._unsent)
            if record.at_end:
                return

    def _background_items(
        self, record: ClaudeRecord, owners: tuple[ClaudeSessionRecord, ...]
    ) -> tuple[BridgeBackgroundItem, ...]:
        turn_running = self._turn_running()
        pids = [owner.pid for owner in owners]
        if turn_running:
            pids.append(self.bridge_pid)
        started = [owner.started_at_ms for owner in owners if owner.started_at_ms is not None]
        return record.background_items(
            session_active=bool(owners) or turn_running,
            running_commands=held_task_outputs(pids) if record.has_commands() else frozenset(),
            agents_since=min(started) / 1000 if started else None,
        )

    def _append_status_if_changed(
        self,
        status: AttachedRunStatus,
        *,
        record: ClaudeRecord | None,
        owners: tuple[ClaudeSessionRecord, ...],
    ) -> None:
        items = (
            ()
            if record is None or status == "unavailable"
            else self._background_items(record, owners)
        )
        model_pair = (record.last_model, record.last_effort) if record is not None else (None, None)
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
                    model=model_pair[0],
                    reasoning_effort=model_pair[1],
                )
            )
            self._status = status
            self._last_background = items
            self._last_model = model_pair
            self._items_since_status = False
            self._resync_status = False

    async def publish_status(
        self,
        record: ClaudeRecord | None,
        status: AttachedRunStatus,
        *,
        owners: tuple[ClaudeSessionRecord, ...],
    ) -> None:
        """Queue the status if it changed and send what the Host does not have yet."""
        self._append_status_if_changed(status, record=record, owners=owners)
        await self.bridge.deliver(self._unsent)

    async def _ack_item(self, item: BridgeInboxItem) -> None:
        await self.bridge.ack(
            item,
            AdmissionReceipt(provider=self.bridge.binding.provider, native_key=item.operation_id),
        )

    async def _build_prompt(
        self, item: BridgeInboxItem, *, inline_images: bool
    ) -> tuple[str, tuple[ImageBlock, ...]] | None:
        if not item.attachments:
            return item.content, ()
        try:
            prepared = await stage_bridge_attachments(
                self.bridge,
                item,
                uploads_dir=self.uploads_dir,
                allow_inline_images=inline_images,
            )
        except (OSError, RuntimeError, TimeoutError, ValueError, httpx.HTTPError) as error:
            _log.warning(
                "Failed to stage attachments for inbox %d (%s)",
                item.inbox_id,
                type(error).__name__,
            )
            return None
        text = combine_prompt_and_notice(item.content, prepared.notice_text)
        return text, prepared.image_blocks()

    async def _build_input(self, item: BridgeInboxItem) -> HarnessInput | None:
        prompt = await self._build_prompt(item, inline_images=True)
        if prompt is None:
            return None
        text, images = prompt
        blocks = (TextBlock(text), *images) if text or not images else images
        return HarnessInput(key=item.operation_id, blocks=blocks)

    # meiva:note
    # An open session gets each message once per process: the socket answers nothing, and the message may wait
    # there for a long tool call to end. The transcript row that carries its id is the only receipt. A
    # process that ends without that row never took the message, so the next one gets it again under the same id.
    async def _post_to_open_session(
        self, item: BridgeInboxItem, owners: tuple[ClaudeSessionRecord, ...]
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
        first_try = operation not in self._posted
        self._posted[operation] = None
        message = PeerMessage(message_id=key_uuid(operation), sender=BRIDGE_SENDER, body=prompt[0])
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

    def _find_cli(self, item: BridgeInboxItem) -> ClaudeResumeOptions | None:
        try:
            options = self.resume_options()
        except OSError as error:
            if not self._cli_missing:
                _log.warning("Inbox %d waits for the Claude CLI: %s", item.inbox_id, error)
            self._cli_missing = True
            return None
        self._cli_missing = False
        return options

    async def _launch_turn(
        self,
        item: BridgeInboxItem,
        cwd: Path,
        harness_input: HarnessInput,
        options: ClaudeResumeOptions,
        wake: asyncio.Event,
    ) -> None:
        async def on_admitted() -> None:
            # The turn goes on without the Host: the next sweep finds the message in the record.
            try:
                await self._ack_item(item)
            except httpx.HTTPError as error:
                _log.warning("Inbox %d is not acked yet (%s)", item.inbox_id, type(error).__name__)
            wake.set()

        try:
            await self.run_turn(options, cwd, harness_input, on_admitted, wake.set)
        except (OSError, RuntimeError, TimeoutError, ValueError, TransportClosedError) as error:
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
        if record is not None and record.has_input(operation):
            await self._ack_item(item)
            _ = self._posted.pop(operation, None)
            return True
        if self._turn_running():
            return False
        if owners:
            await self._post_to_open_session(item, owners)
            return False
        if cwd is None or operation in self._resumed:
            return False
        options = self._find_cli(item)
        if options is None:
            return False
        harness_input = await self._build_input(item)
        if harness_input is None:
            return False
        _ = self._posted.pop(operation, None)
        self._resumed.add(operation)
        self._active_turn = tasks.create_task(
            self._launch_turn(item, cwd, harness_input, options, wake)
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

    async def _follow_subagents(
        self, record: ClaudeRecord | None, *, wake: asyncio.Event, behind: bool
    ) -> None:
        """Read the sub-agent records of a held session. What they have appended is read before
        the status; records still behind are read after the inbox, one bounded step per cycle."""
        if record is None or record.subagents.caught_up == behind:
            return
        await asyncio.to_thread(record.subagents.refresh)
        if behind:
            wake.set()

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
        # Read the record to its end first: the status depends on the turn it leaves open.
        await self.bridge.deliver(self._unsent)
        if record is not None:
            await self._project_record(record)
        held = record if owners or self._turn_running() else None
        await self._follow_subagents(held, wake=wake, behind=False)
        status = extract_session_status(
            owners,
            has_transcript=has_transcript,
            turn_running=self._turn_running(),
            turn_open=record is not None and record.turn_open,
        )
        await self.publish_status(record, status, owners=owners)
        if status != "unavailable":
            cwd = self._resolve_cwd(owners, transcript if has_transcript else None)
            await self.sweep(owners=owners, cwd=cwd, record=record, wake=wake, tasks=tasks)
        await self._follow_subagents(held, wake=wake, behind=True)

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
