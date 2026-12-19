from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass, field

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.background.tracker import BackgroundTracker
from base.lm.harness.antigravity.config import AntigravityConfig
from base.lm.harness.antigravity.foreground import PromptTurn
from base.lm.harness.antigravity.mapping import NativeReply, OutputProjection
from base.lm.harness.antigravity.subagent_files import IdleReplies, SubagentReader
from base.lm.harness.antigravity.transcript import ParseState, parse_row
from base.lm.harness.antigravity.transcript.input_store import observe_inputs
from base.lm.harness.antigravity.transcript.snapshot import TranscriptSnapshot
from base.lm.harness.antigravity.transport import AgyTransport, TransportClosedError
from base.lm.harness.base_session import BaseHarnessSession
from base.lm.harness.events import BridgeEvent, ContextCompacted, ToolResult, ToolUse
from base.lm.harness.session import SessionClock, SessionClosedError
from base.lm.harness.session.failure import (
    CompactCompletion,
    CompactWhileRunningError,
    HarnessCompactError,
)
from base.lm.harness.session.transcript.entries import Compaction
from base.log import logger

# meiva:note
# Session-side operations over the parent transcript: live compaction observation/request, input
# acknowledgement, idle replay and parent background activity, plus the transport timing refresh
# that follows the same live conversation. Kept separate from `AgySession` so the session stays an
# orchestrator under its file budget.
# meiva:link base/lm/harness/antigravity/docs/antigravity.md


def _completed_checkpoints(
    rows: list[dict[str, object]], offsets: tuple[int, ...], start: int
) -> int:
    count = 0
    for index in range(start, len(rows)):
        offset = offsets[index] if index < len(offsets) else index
        _, entries = parse_row(ParseState(), rows[index], offset=offset)
        count += sum(isinstance(entry, Compaction) for entry in entries)
    return count


class CompactionWatcher:
    def __init__(self) -> None:
        self._count: int = 0
        self._scanned_rows: int = 0
        self._file_id: tuple[int, int] | None = None

    def reset(self) -> None:
        self._count = 0
        self._scanned_rows = 0
        self._file_id = None

    def observe(self, transcript: TranscriptSnapshot, *, baseline: bool = False) -> int:
        rows, offsets = transcript.rows, transcript.offsets
        replaced = self._file_id is not None and transcript.file_id != self._file_id
        if replaced or self._scanned_rows > len(rows):
            self._count = _completed_checkpoints(rows, offsets, 0)
            new = 0
        else:
            new = _completed_checkpoints(rows, offsets, self._scanned_rows)
            self._count += new
        self._scanned_rows = len(rows)
        self._file_id = transcript.file_id
        return 0 if baseline else new


@dataclass(slots=True)
class PendingCompact:
    completion: CompactCompletion = field(default_factory=CompactCompletion)
    request: int | None = None


class SessionOperations(BaseHarnessSession[AntigravityConfig]):
    _compactions: CompactionWatcher
    _compact: PendingCompact | None
    _prompt_turn: PromptTurn | None
    _transport: AgyTransport | None
    _idle_replies: IdleReplies
    _projection: OutputProjection | None
    _adopted: set[str]
    _subagents: SubagentReader
    _background: BackgroundTracker
    _await_background_reply: Callable[[], Awaitable[None]]
    _retire_transport: Callable[[AgyTransport, BaseException | None], None]
    _await_retirement: Callable[[], Awaitable[None]]
    _open_transport: Callable[[str | None], Awaitable[AgyTransport]]
    _finish_background_reply: Callable[[NativeReply], None]
    _live_transport: Callable[[], AgyTransport | None]
    _ack_input: Callable[[PromptTurn, str], None]
    transcript: Callable[[], TranscriptSnapshot]

    def _require_compact_ready(self) -> None:
        if self._closed:
            raise SessionClosedError("session is closed")
        if self._session_id is None:
            raise SessionClosedError("session is not started")
        if self._prompt_turn is not None or self._active is not None:
            raise CompactWhileRunningError("Antigravity cannot compact while a turn is running")
        if self._compact is not None:
            raise HarnessCompactError("Antigravity compaction is already in progress")

    async def compact(self) -> None:
        self._require_compact_ready()
        await self._await_background_reply()
        self._require_compact_ready()
        transport = self._transport
        if transport is None:
            await self._await_retirement()
            transport = await self._open_transport(self._session_id)
        pending = PendingCompact()
        self._compact = pending
        try:
            pending.request = transport.compact()
            await transport.flush_prompt()
        except HarnessCompactError:
            if self._compact is pending:
                self._compact = None
            raise
        except (TimeoutError, TransportClosedError, OSError) as exc:
            if self._compact is pending:
                self._compact = None
            self._retire_transport(transport, exc)
            raise HarnessCompactError(f"agy ACP compact failed: {exc}") from exc
        try:
            await pending.completion.done.wait()
            pending.completion.raise_if_failed()
        finally:
            if self._compact is pending:
                self._compact = None

    def _fail_compact(self, message: str) -> None:
        if self._compact is not None:
            self._compact.completion.fail(message)

    def _handle_compact_result(self, request: int, response: dict[str, object]) -> bool:
        pending = self._compact
        if pending is None or pending.request != request:
            return False
        self._complete_compact_result(pending, response)
        return True

    def _complete_compact_result(
        self, pending: PendingCompact, response: dict[str, object]
    ) -> None:
        error = response.get("error")
        if error is not None:
            detail = error.get("message") if is_object_dict(error) else error
            pending.completion.fail(f"agy ACP compact rejected: {detail}")
            return
        result = response.get("result")
        stop = result.get("stopReason") if is_object_dict(result) else None
        if stop not in (None, "end_turn"):
            pending.completion.fail(f"agy ACP compact failed with stopReason {stop!r}")
            return
        self._observe_compaction(self.transcript())
        if not pending.completion.compacted:
            pending.completion.fail("agy ACP compact finished without a new checkpoint")
            return
        pending.completion.mark_confirmed()

    def _observe_compaction(self, transcript: TranscriptSnapshot, *, emit: bool = True) -> None:
        new = self._compactions.observe(transcript, baseline=not emit)
        if not new:
            return
        turn = self._prompt_turn
        turn_id = turn.ticket.turn_id if turn is not None else None
        for _ in range(new):
            self._emit(ContextCompacted(turn_id=turn_id))
        if emit and self._compact is not None:
            self._compact.completion.mark_compacted()

    def _observe_transcript_inputs(self, turn: PromptTurn, transcript: TranscriptSnapshot) -> None:
        self._observe_compaction(transcript)
        for key in observe_inputs(transcript.rows, transcript.fresh, (*turn.keys, *self._adopted)):
            self._ack_input(turn, key)

    def _replay_idle(self) -> None:
        if result := self._subagents.replay_idle(
            self._idle_replies, self._projection, self._session_id
        ):
            projection, replies, needed = result
            for reply in replies:
                self._finish_background_reply(reply)
            self._projection = projection if needed or self._background.has_detached else None
            self._background.signal()

    async def _ack_adopted(self, transport: AgyTransport) -> None:
        try:
            trajectory = await transport.trajectory(conversation_id=self._session_id)
        except (OSError, RuntimeError):
            return
        keys = self._adopted.intersection(trajectory.client_message_ids())
        if self._live_transport() is not transport or not keys:
            return
        turn = self._active
        turn_id = turn.turn_id if turn is not None else self._mint_turn_id()
        for key in keys:
            self._apply(self._ledger.in_context(key, turn_id))
        self._adopted.difference_update(keys)

    def _observe_parent_activity(
        self, turn: PromptTurn, rows: list[dict[str, object]] | None
    ) -> None:
        resolved = self._subagents.observe_parent(
            turn,
            rows,
            self._session_id,
            self._emit_parent_tool,
            limit=self.config.max_buffered_events,
            on_command=self._background.observe_launched_command,
            on_command_done=self._background.observe_completed_command,
        )
        for row_index, notice in resolved:
            self._background.on_wakeup(turn.ticket.turn_id)
            self._background.observe_notice(notice.sender, notice.prompt, row_index=row_index)

    def _emit_parent_tool(self, event: BridgeEvent) -> None:
        self._emit(event)
        if isinstance(event, ToolUse | ToolResult):
            self._background.observe_tool(event, include_schedules=False)

    def _track_schedule(self, event: ToolUse | ToolResult) -> None:
        self._background.observe_tool(event)


async def fetch_descendants(
    live_transport: Callable[[], AgyTransport | None],
    *,
    max_age: float,
    force_fresh: bool,
) -> tuple[Mapping[str, int], frozenset[str]] | None:
    transport = live_transport()
    if transport is None:
        return None
    snap = await transport.descendant_snapshot(max_age=0.0 if force_fresh else max_age)
    if live_transport() is not transport:
        return None
    return snap.active_descendants, snap.active_direct


class TimingRefresh:
    def __init__(
        self,
        clock: SessionClock,
        spawn: Callable[[Coroutine[object, object, None]], asyncio.Task[None]],
        *,
        agent_id: int | None,
        interval: float,
    ) -> None:
        self._clock = clock
        self._spawn = spawn
        self._agent_id = agent_id
        self._interval = interval
        self._task: asyncio.Task[None] | None = None
        self._pending = False
        self._last: float | None = None

    def request(self, transport: AgyTransport, active: Callable[[], bool]) -> None:
        if not transport.has_timing_record():
            return
        self._pending = True
        if self._task is None or self._task.done():
            self._task = self._spawn(self._run(transport, active))

    def cancel(self) -> None:
        self._pending = False
        task, self._task = self._task, None
        if task is not None and not task.done() and task is not asyncio.current_task():
            _ = task.cancel()

    def _wait_seconds(self) -> float:
        return (
            0.0
            if self._last is None
            else max(0.0, self._interval - (self._clock.monotonic() - self._last))
        )

    async def _run(self, transport: AgyTransport, active: Callable[[], bool]) -> None:
        try:
            while self._pending and active():
                wait = self._wait_seconds()
                if wait > 0.0:
                    await self._clock.asleep(wait)
                    if not active():
                        return
                self._pending = False
                self._last = self._clock.monotonic()
                if not await self._collect(transport, active):
                    return
        finally:
            if self._task is asyncio.current_task():
                self._task = None

    async def _collect(self, transport: AgyTransport, active: Callable[[], bool]) -> bool:
        try:
            _ = await transport.trajectory()
        except Exception as exc:
            if active():
                logger.warning(
                    "agent {agent_id}: background timing refresh failed ({error}); "
                    "provider execution is unchanged",
                    event="harness_timing_collection_failed",
                    phase="refresh",
                    agent_id=self._agent_id,
                    error=type(exc).__name__,
                )
            return False
        return True
