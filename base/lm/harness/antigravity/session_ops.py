from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from base.api_contracts.harness.arp.events import ArpEvent, ContextCompacted, ToolResult, ToolUse
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.background.tracker import BackgroundTracker
from base.lm.harness.antigravity.config import AntigravityConfig
from base.lm.harness.antigravity.foreground import PromptTurn
from base.lm.harness.antigravity.mapping import NativeReply, OutputProjection
from base.lm.harness.antigravity.subagent_files import IdleReplies, SubagentReader
from base.lm.harness.antigravity.trajectory import DescendantSnapshot
from base.lm.harness.antigravity.transcript import ParseState, parse_row
from base.lm.harness.antigravity.transcript.input_store import (
    record_bound_inputs,
    verified_context_keys,
    verified_received_keys,
)
from base.lm.harness.antigravity.transcript.snapshot import TranscriptSnapshot
from base.lm.harness.antigravity.transport import AgyTransport, TransportClosedError
from base.lm.harness.base_session import BaseHarnessSession, wait_compact_completion
from base.lm.harness.session import SessionClosedError
from base.lm.harness.session.failure import (
    CompactCompletion,
    CompactWhileRunningError,
    HarnessCompactError,
)
from base.lm.harness.session.transcript.entries import Compaction

# meiva:note
# Session-side operations over the parent transcript: live compaction observation/request, input
# acknowledgement, idle replay and parent background activity.
# meiva:link base/lm/harness/antigravity/docs/antigravity.md


def _checkpoint_ids(
    rows: list[dict[str, object]],
    offsets: tuple[int, ...],
    start: int,
    file_id: tuple[int, int] | None,
) -> list[tuple[tuple[int, int] | None, int, str]]:
    found: list[tuple[tuple[int, int] | None, int, str]] = []
    for index in range(start, len(rows)):
        offset = offsets[index] if index < len(offsets) else index
        _, entries = parse_row(ParseState(), rows[index], offset=offset)
        if any(isinstance(entry, Compaction) for entry in entries):
            found.append(
                (
                    file_id,
                    offset,
                    json.dumps(rows[index], sort_keys=True, separators=(",", ":")),
                )
            )
    return found


class CompactionWatcher:
    def __init__(self) -> None:
        self._scanned_rows: int = 0
        self._file_id: tuple[int, int] | None = None
        self._seen: set[tuple[tuple[int, int] | None, int, str]] = set()

    def reset(self) -> None:
        self._scanned_rows = 0
        self._file_id = None
        self._seen.clear()

    def observe(self, transcript: TranscriptSnapshot, *, baseline: bool = False) -> int:
        rows, offsets = transcript.rows, transcript.offsets
        replaced = self._file_id is not None and transcript.file_id != self._file_id
        reset = replaced or self._scanned_rows > len(rows)
        start = 0 if reset else self._scanned_rows
        new = 0
        for identity in _checkpoint_ids(rows, offsets, start, transcript.file_id):
            if identity in self._seen:
                continue
            self._seen.add(identity)
            if not reset and not baseline:
                new += 1
        self._scanned_rows = len(rows)
        self._file_id = transcript.file_id
        return 0 if baseline or reset else new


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

    def _require_compact_ready(self, *, check_pending: bool = True) -> None:
        if self._closed:
            raise SessionClosedError("session is closed")
        if self._session_id is None:
            raise SessionClosedError("session is not started")
        if self._prompt_turn is not None or self._active is not None:
            raise CompactWhileRunningError("Antigravity cannot compact while a turn is running")
        if check_pending and self._compact is not None:
            raise HarnessCompactError("Antigravity compaction is already in progress")

    async def compact(self) -> None:
        self._require_compact_ready()
        pending = PendingCompact()
        self._compact = pending
        transport: AgyTransport | None = None
        try:
            try:
                await self._await_background_reply()
                self._require_compact_ready(check_pending=False)
                transport = self._transport
                if transport is None:
                    await self._await_retirement()
                    transport = await self._open_transport(self._session_id)
                pending.request = transport.compact()
                await transport.flush_prompt()
            except HarnessCompactError:
                raise
            except SessionClosedError as exc:
                pending.completion.raise_if_failed()
                if self._closed:
                    raise
                raise HarnessCompactError(f"agy ACP compact failed: {exc}") from exc
            except (TimeoutError, TransportClosedError, OSError) as exc:
                if transport is not None:
                    self._retire_transport(transport, exc)
                raise HarnessCompactError(f"agy ACP compact failed: {exc}") from exc
            except Exception as exc:
                raise HarnessCompactError(f"agy ACP compact failed: {exc}") from exc
            await wait_compact_completion(
                pending.completion,
                missing="agy ACP compact finished without a new checkpoint",
                grace_seconds=self.config.compact_boundary_seconds,
            )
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

    def _observe_transcript_inputs(
        self,
        turn: PromptTurn,
        transcript: TranscriptSnapshot,
        *,
        model_output: bool = False,
    ) -> None:
        self._observe_compaction(transcript)
        if transcript.fresh is not None:
            record_bound_inputs(*transcript.fresh)
        if model_output:
            turn.output_after_input_keys.update(verified_received_keys(transcript.rows, turn.keys))
        for key in verified_context_keys(
            transcript.rows,
            turn.keys,
            model_output_keys=turn.output_after_input_keys,
        ):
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

    def _emit_parent_tool(self, event: ArpEvent) -> None:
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
) -> DescendantSnapshot | None:
    transport = live_transport()
    if transport is None:
        return None
    snap = await transport.descendant_snapshot(max_age=0.0 if force_fresh else max_age)
    if live_transport() is not transport:
        return None
    return snap
