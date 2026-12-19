from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from base.host.boundary.untyped import object_of
from base.host.env.harness_binaries import resolve_user_home
from base.lm.harness.antigravity.background import (
    parent_background_commands,
    parent_completed_commands,
)
from base.lm.harness.antigravity.background.tracker import BackgroundTracker
from base.lm.harness.antigravity.config import AntigravityConfig
from base.lm.harness.antigravity.foreground import PromptTurn
from base.lm.harness.antigravity.mapping import (
    BackgroundNotice,
    ChildLookup,
    Frame,
    NativeReply,
    OutputProjection,
)
from base.lm.harness.antigravity.subagents import Child, parent_spawns, parse_child
from base.lm.harness.antigravity.transcript import completed_checkpoint
from base.lm.harness.antigravity.transcript.input_store import observe_inputs
from base.lm.harness.antigravity.transcript.snapshot import (
    IncrementalTranscriptReader,
    TranscriptSnapshot,
    transcript_path,
)
from base.lm.harness.antigravity.transport import AgyTransport, TransportClosedError
from base.lm.harness.base_session import BaseHarnessSession
from base.lm.harness.events import BridgeEvent, ContextCompacted, ToolResult, ToolUse
from base.lm.harness.session import SessionClosedError
from base.lm.harness.session.transcript.record_file import RecordFile, RecordPrefix
from base.log import logger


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
        rows = transcript.rows
        old_count = self._count
        if transcript.file_id != self._file_id or self._scanned_rows > len(rows):
            count = sum(1 for row in rows if completed_checkpoint(row))
            new = max(0, count - old_count)
            self._count = max(old_count, count)
        else:
            new = sum(1 for row in rows[self._scanned_rows :] if completed_checkpoint(row))
            self._count = old_count + new
        self._scanned_rows = len(rows)
        self._file_id = transcript.file_id
        return 0 if baseline else new


# meiva:note
# Session-side operations over the parent transcript: live compaction observation/request,
# input acknowledgement, idle replay and parent background activity. Kept beside the reader
# that owns the same record so `AgySession` stays an orchestrator under its file budget.
# meiva:link base/lm/harness/antigravity/docs/antigravity.md
class SessionOperations(BaseHarnessSession[AntigravityConfig]):
    _compactions: CompactionWatcher
    _prompt_turn: PromptTurn | None
    _transport: AgyTransport | None
    _idle_replies: IdleReplies
    _projection: OutputProjection | None
    _adopted: set[str]
    _subagents: SubagentReader
    _background: BackgroundTracker

    async def _await_background_reply(self) -> None:
        raise NotImplementedError

    def _retire_transport(
        self, transport: AgyTransport, error: BaseException | None = None
    ) -> None:
        raise NotImplementedError

    async def _await_retirement(self) -> None:
        raise NotImplementedError

    async def _open_transport(self, resume: str | None) -> AgyTransport:
        raise NotImplementedError

    def _finish_background_reply(self, reply: NativeReply) -> None:
        raise NotImplementedError

    def _live_transport(self) -> AgyTransport | None:
        raise NotImplementedError

    def _ack_input(self, turn: PromptTurn, key: str) -> None:
        raise NotImplementedError

    def _observe_compaction(self, transcript: TranscriptSnapshot, *, emit: bool = True) -> None:
        new = self._compactions.observe(transcript, baseline=not emit)
        if not new:
            return
        turn = self._prompt_turn
        turn_id = turn.ticket.turn_id if turn is not None else None
        for _ in range(new):
            self._emit(ContextCompacted(turn_id=turn_id))

    async def compact(self) -> None:
        if self._closed:
            raise SessionClosedError("session is closed")
        if self._session_id is None:
            raise SessionClosedError("session is not started")
        await self._await_background_reply()
        transport = self._transport
        if transport is None:
            await self._await_retirement()
            transport = await self._open_transport(self._session_id)
        try:
            await transport.compact()
        except (TimeoutError, TransportClosedError, OSError) as exc:
            self._retire_transport(transport, exc)
            raise SessionClosedError("agy ACP compact failed") from exc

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


@dataclass(slots=True)
class IdleReplies:
    offset: int
    max_buffered_events: int
    pending: bool = False
    startup_prefix: RecordPrefix | None = None
    reader: IncrementalTranscriptReader | None = None
    _signature: tuple[int, ...] | None = None
    _frames: deque[Frame] = field(init=False)
    _unregistered: tuple[BackgroundNotice, ...] = ()

    def __post_init__(self) -> None:
        self._frames = deque(maxlen=self.max_buffered_events)

    def note_frame(self, frame: Frame) -> None:
        self.pending = True
        self._frames.append(frame)
        self._signature = None

    def replay(
        self,
        projection: OutputProjection | None,
        session_id: str | None,
        subagents: ChildLookup,
        *,
        home: Path | None,
        watch_record: bool = False,
    ) -> tuple[OutputProjection, tuple[NativeReply, ...], bool] | None:
        if any(notice.belongs_to(session_id, subagents) for notice in self._unregistered):
            self._signature = None
        transcript = self.changed(
            session_id, home=home, projecting=projection is not None or watch_record
        )
        if transcript is None:
            return None
        if (prefix := self.startup_prefix) is not None:
            if watch_record and not transcript.matches_prefix:
                return None
            self.startup_prefix = None
            if transcript.matches_prefix:
                self.offset = prefix.count
        projection = projection or OutputProjection(self.offset)
        projection.pending.extend(self._frames)
        self._frames.clear()
        _ = deque(projection.project(transcript.rows, idle=True), maxlen=0)
        replies = tuple(projection.background_replies(transcript, session_id, subagents))
        projection.retain_native_prefix(transcript.rows)
        notices = projection.pending_notices(transcript.rows)
        self._unregistered = tuple(n for n in notices if not n.belongs_to(session_id, subagents))
        needed = bool(notices) or projection.has_undrained_native
        if not needed:
            self.offset = len(transcript.rows)
        return projection, replies, needed

    def changed(
        self, session_id: str | None, *, home: Path | None, projecting: bool
    ) -> TranscriptSnapshot | None:
        if not (self.pending or projecting) or session_id is None:
            return None
        path = transcript_path(session_id, home=home)
        if path is None:
            return None
        signature = RecordFile(path).watch_signature()
        if signature is None or signature == self._signature:
            return None
        read = self.reader.read if self.reader else TranscriptSnapshot.read
        transcript = read(path, prefix=self.startup_prefix)
        if transcript.file_id is None:
            return None
        self._signature = signature
        return transcript


@dataclass(slots=True)
class SubagentReader:
    home: Path | None
    watch_record: bool = False
    reader: IncrementalTranscriptReader = field(default_factory=IncrementalTranscriptReader)
    _warned: set[str] = field(default_factory=set)
    _deferred: dict[int, NativeReply] = field(default_factory=dict[int, NativeReply])

    def read_transcript(self, session_id: str | None) -> TranscriptSnapshot:
        return self.reader.for_session(session_id, home=self.home)

    def reset_transcript(self) -> None:
        self.reader.reset()

    def defer_replies(self, projection: OutputProjection | None, session_id: str | None) -> None:
        if projection is not None and session_id is not None:
            transcript = self.read_transcript(session_id)
            for reply in projection.background_replies(transcript, session_id, None):
                self._deferred[reply.record_start] = reply

    def _registered_replies(self, session_id: str | None) -> tuple[NativeReply, ...]:
        if session_id is None or not self._deferred:
            return ()
        children = {child.conversation_id for child in self._children(session_id)}
        return tuple(
            self._deferred.pop(index)
            for index, reply in tuple(self._deferred.items())
            if reply.notice.sender in children
        )

    def replay_idle(
        self, idle: IdleReplies, projection: OutputProjection | None, session_id: str | None
    ) -> tuple[OutputProjection | None, tuple[NativeReply, ...], bool] | None:
        idle.reader = self.reader
        current = idle.replay(
            projection, session_id, self, home=self.home, watch_record=self.watch_record
        )
        deferred = self._registered_replies(session_id)
        if current is not None:
            projection, replies, needed = current
            return projection, (*deferred, *replies), needed
        return (projection, deferred, projection is not None) if deferred else None

    def changed_parent(
        self, session_id: str | None, turn: PromptTurn, *, retry: bool
    ) -> TranscriptSnapshot | None:
        path = transcript_path(session_id, home=self.home) if session_id else None
        if path is None:
            return None
        signature = RecordFile(path).watch_signature()
        if signature is None or (signature == turn.parent_signature and not retry):
            return None
        turn.parent_signature = signature
        return self.reader.read(path)

    def observe_parent(
        self,
        turn: PromptTurn,
        rows: Sequence[dict[str, object]] | None,
        session_id: str | None,
        emit: Callable[[BridgeEvent], None],
        *,
        limit: int,
        on_command: Callable[[str, Mapping[str, object], str], None] | None = None,
        on_command_done: Callable[[str], None] | None = None,
    ) -> tuple[tuple[int, BackgroundNotice], ...]:
        if rows is not None:
            self._observe_parent_rows(
                turn, rows[turn.transcript_offset :], emit, on_command, on_command_done
            )
        pending = turn.pending_parent_notices
        if session_id is None or not pending:
            return ()
        children = turn.announced_spawns | {
            child.conversation_id for child in self._children(session_id)
        }
        if rows is not None:
            children.update(
                call.tool_use_id for call, _ in parent_spawns(rows, turn_id=turn.ticket.turn_id)
            )
        verified = [
            (index, notice)
            for index, notice in pending.items()
            if notice.sender in children or notice.belongs_to(session_id)
        ]
        for index, _ in verified:
            del pending[index]
        while pending and len(pending) > limit:
            del pending[next(iter(pending))]
        return tuple((turn.transcript_offset + index, notice) for index, notice in verified)

    def _observe_parent_rows(
        self,
        turn: PromptTurn,
        parent_rows: Sequence[dict[str, object]],
        emit: Callable[[BridgeEvent], None],
        on_command: Callable[[str, Mapping[str, object], str], None] | None = None,
        on_command_done: Callable[[str], None] | None = None,
    ) -> None:
        start = turn.parent_rows_seen
        turn.parent_rows_seen = max(start, len(parent_rows))
        for call, result in parent_spawns(parent_rows, turn_id=turn.ticket.turn_id):
            if call.tool_use_id not in turn.announced_spawns:
                turn.announced_spawns.add(call.tool_use_id)
                emit(call)
                emit(result)
        self._observe_parent_commands(turn, parent_rows, on_command, on_command_done)
        unfinished = turn.unfinished_parent_notices
        for index in (*sorted(unfinished), *range(start, len(parent_rows))):
            if index >= len(parent_rows):
                continue
            row = parent_rows[index]
            if row.get("type") == "SYSTEM_MESSAGE" and row.get("status") == "RUNNING":
                unfinished.add(index)
                continue
            unfinished.discard(index)
            if (notice := BackgroundNotice.from_record(row, index)) is not None:
                turn.pending_parent_notices[index] = notice

    def _observe_parent_commands(
        self,
        turn: PromptTurn,
        parent_rows: Sequence[dict[str, object]],
        on_command: Callable[[str, Mapping[str, object], str], None] | None,
        on_command_done: Callable[[str], None] | None,
    ) -> None:
        if on_command is not None:
            for task_id, args, content in parent_background_commands(parent_rows):
                if task_id not in turn.announced_commands:
                    turn.announced_commands.add(task_id)
                    on_command(task_id, args, content)
        if on_command_done is not None and turn.announced_commands:
            for task_id in parent_completed_commands(parent_rows, turn.announced_commands):
                if task_id not in turn.completed_commands:
                    turn.completed_commands.add(task_id)
                    on_command_done(task_id)

    def has_children(self, conversation_id: str | None) -> bool:
        return conversation_id is not None and bool(self._children(conversation_id))

    def is_child(self, conversation_id: str, child_id: str) -> bool:
        return any(child.conversation_id == child_id for child in self._children(conversation_id))

    def child_label(self, conversation_id: str | None, child_id: str) -> str | None:
        if conversation_id is None:
            return None
        for child in self._children(conversation_id):
            if child.conversation_id == child_id:
                return child.label
        return None

    def _children(self, conversation_id: str) -> list[Child]:
        directory = (
            resolve_user_home(self.home)
            / ".gemini"
            / "antigravity-cli"
            / "brain"
            / conversation_id
            / ".system_generated"
            / "subagents"
        )
        if not directory.is_dir():
            return []
        children: list[Child] = []
        for path in sorted(directory.glob("*.json")):
            child = self._read(path)
            if child is not None:
                children.append(child)
        return children

    def _read(self, path: Path) -> Child | None:
        try:
            child = parse_child(object_of(json.loads, path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            child = None
        if child is None and str(path) not in self._warned:
            self._warned.add(str(path))
            logger.warning(
                "[{label}] {body}",
                label="harness",
                event="agy_subagent_descriptor_unreadable",
                body=f"an Antigravity sub-agent descriptor could not be read: {path.name}",
            )
        return child
