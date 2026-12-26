from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from base.api_contracts.harness.arp.events import ArpEvent, HarnessCause, ToolResult, ToolUse
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.background import (
    MANAGE_SUBAGENTS,
    MANAGE_TASK_TOOL,
    RUN_COMMAND_TOOL,
    SCHEDULE_TOOL,
    SEND_MESSAGE,
    parent_background_commands,
    parent_completed_commands,
    parent_schedule_tasks,
)
from base.lm.harness.antigravity.mapping import (
    BackgroundNotice,
    ChildLookup,
    Frame,
    NativeReply,
    OutputProjection,
)
from base.lm.harness.antigravity.subagents import (
    INVOKE_SUBAGENT,
    Child,
    addressed_child,
    parent_spawns,
    parse_child,
)
from base.lm.harness.antigravity.transcript.snapshot import (
    IncrementalTranscriptReader,
    TranscriptSnapshot,
    transcript_path,
)
from base.lm.harness.antigravity.turns.foreground import PromptTurn
from base.lm.harness.antigravity.wire.acp import PlannerRowCodec
from base.lm.harness.session.transcript.record_file import RecordFile, RecordPrefix
from base.log import logger

_TERMINAL_GENERIC_STATUSES = frozenset({"DONE", "ERROR", "INVALID", "CANCELED", "CANCELLED"})


class _IdleToolSink(Protocol):
    def __call__(self, event: ToolUse | ToolResult, *, include_schedules: bool) -> None: ...


def _paired_call(
    planner: Mapping[str, object], result: Mapping[str, object]
) -> Mapping[str, object] | None:
    calls = planner.get("tool_calls")
    start, end = planner.get("step_index"), result.get("step_index")
    if type(start) is not int or type(end) is not int or not is_object_list(calls):
        return None
    offset = end - start - 1
    if not 0 <= offset < len(calls):
        return None
    call = calls[offset]
    return call if is_object_dict(call) else None


def _strip_stamps(content: str) -> str:
    lines = content.splitlines()
    start = 0
    while start < len(lines) and lines[start].startswith(("Created At:", "Completed At:")):
        start += 1
    return "\n".join(lines[start:]).strip()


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
    activity_offset: int | None = None
    _activity_file_id: tuple[int, int] | None = None
    _activity_planner_index: int | None = None
    _activity_planner_status: object = None
    _running_command_rows: dict[int, tuple[int, str]] = field(
        default_factory=dict[int, tuple[int, str]]
    )
    _running_tool_rows: dict[int, int] = field(default_factory=dict[int, int])
    _running_progress_rows: dict[int, None] = field(default_factory=dict[int, None])
    _pending_launch_rows: dict[int, int] = field(default_factory=dict[int, int])
    _running_notice_rows: dict[int, None] = field(default_factory=dict[int, None])

    def __post_init__(self) -> None:
        self._frames = deque(maxlen=self.max_buffered_events)
        if self.activity_offset is None and self.startup_prefix is None:
            self.activity_offset = self.offset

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
        on_transcript: Callable[[TranscriptSnapshot], None] | None = None,
    ) -> tuple[OutputProjection, tuple[NativeReply, ...], bool] | None:
        if any(notice.belongs_to(session_id, subagents) for notice in self._unregistered):
            self._signature = None
        transcript = self.changed(
            session_id, home=home, projecting=projection is not None or watch_record
        )
        if transcript is None:
            return None
        if not self._resolve_startup_prefix(transcript, watch_record=watch_record):
            return None
        if on_transcript is not None:
            on_transcript(transcript)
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

    def _resolve_startup_prefix(
        self, transcript: TranscriptSnapshot, *, watch_record: bool
    ) -> bool:
        if (prefix := self.startup_prefix) is None:
            return True
        if watch_record and not transcript.matches_prefix:
            return False
        self.startup_prefix = None
        if transcript.matches_prefix:
            self.offset = prefix.count
        if self.activity_offset is None:
            self.activity_offset = self.offset
        return True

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
            if any(n.sender in children for n in (reply.notice, *reply.extra_notices))
        )

    def replay_idle(
        self,
        idle: IdleReplies,
        projection: OutputProjection | None,
        session_id: str | None,
        *,
        on_transcript: Callable[[TranscriptSnapshot], None] | None = None,
    ) -> tuple[OutputProjection | None, tuple[NativeReply, ...], bool] | None:
        idle.reader = self.reader
        current = idle.replay(
            projection,
            session_id,
            self,
            home=self.home,
            watch_record=self.watch_record,
            on_transcript=on_transcript,
        )
        deferred = self._registered_replies(session_id)
        if current is not None:
            projection, replies, needed = current
            return projection, (*deferred, *replies), needed
        return (projection, deferred, projection is not None) if deferred else None

    def observe_idle(
        self,
        idle: IdleReplies,
        transcript: TranscriptSnapshot,
        session_id: str | None,
        *,
        limit: int,
        on_tool: _IdleToolSink,
        on_command: Callable[[str, Mapping[str, object], str], None],
        on_command_done: Callable[[str], None],
        on_command_notice: Callable[[str, str], None],
        on_schedule: Callable[[str, Mapping[str, object]], bool],
        on_progress: Callable[[], None] | None = None,
    ) -> None:
        if idle.startup_prefix is not None or idle.activity_offset is None:
            return
        rows = transcript.rows
        file_id = transcript.file_id
        if len(rows) < idle.activity_offset:
            _reset_idle_cursor(idle, len(rows), file_id)
            return
        if file_id is not None:
            idle._activity_file_id = file_id
        progressed = self._revisit_idle_running(
            idle,
            rows,
            session_id,
            limit=limit,
            on_tool=on_tool,
            on_command=on_command,
            on_command_done=on_command_done,
            on_command_notice=on_command_notice,
            on_schedule=on_schedule,
        )
        start = idle.activity_offset
        idle.activity_offset = len(rows)
        for index in range(start, len(rows)):
            progressed = (
                self._observe_idle_row(
                    idle,
                    index,
                    rows,
                    session_id,
                    limit=limit,
                    on_tool=on_tool,
                    on_command=on_command,
                    on_command_notice=on_command_notice,
                    on_schedule=on_schedule,
                )
                or progressed
            )
        if progressed and on_progress is not None:
            on_progress()

    def _observe_idle_row(
        self,
        idle: IdleReplies,
        index: int,
        rows: Sequence[dict[str, object]],
        session_id: str | None,
        *,
        limit: int,
        on_tool: _IdleToolSink,
        on_command: Callable[[str, Mapping[str, object], str], None],
        on_command_notice: Callable[[str, str], None],
        on_schedule: Callable[[str, Mapping[str, object]], bool],
    ) -> bool:
        row = rows[index]
        kind = row.get("type")
        if kind == "PLANNER_RESPONSE":
            idle._activity_planner_index = index
            idle._activity_planner_status = row.get("status")
            return True
        if kind == "SYSTEM_MESSAGE":
            if row.get("status") == "RUNNING":
                idle._running_notice_rows[index] = None
                _trim_dict(idle._running_notice_rows, limit)
            else:
                self._handle_idle_notice(index, row, session_id, on_command_notice)
            return True
        if kind == "GENERIC":
            if idle._activity_planner_index is not None:
                self._handle_idle_generic(
                    idle,
                    index,
                    idle._activity_planner_index,
                    rows,
                    limit=limit,
                    on_tool=on_tool,
                    on_command=on_command,
                    on_schedule=on_schedule,
                )
            elif row.get("status") not in _TERMINAL_GENERIC_STATUSES:
                idle._running_progress_rows[index] = None
                _trim_dict(idle._running_progress_rows, limit)
            return True
        return False

    def _revisit_idle_running(
        self,
        idle: IdleReplies,
        rows: Sequence[dict[str, object]],
        session_id: str | None,
        *,
        limit: int,
        on_tool: _IdleToolSink,
        on_command: Callable[[str, Mapping[str, object], str], None],
        on_command_done: Callable[[str], None],
        on_command_notice: Callable[[str, str], None],
        on_schedule: Callable[[str, Mapping[str, object]], bool],
    ) -> bool:
        progressed = self._revisit_pending_launches(
            idle,
            rows,
            limit=limit,
            on_tool=on_tool,
            on_command=on_command,
            on_schedule=on_schedule,
        )
        progressed = _revisit_planner_status(idle, rows) or progressed
        progressed = _revisit_progress_rows(idle, rows) or progressed
        progressed = _revisit_running_commands(idle, rows, on_command_done) or progressed
        for index, planner_index in tuple(idle._running_tool_rows.items()):
            if index >= len(rows) or planner_index >= len(rows):
                continue
            row = rows[index]
            if row.get("status") not in _TERMINAL_GENERIC_STATUSES:
                continue
            del idle._running_tool_rows[index]
            progressed = True
            self._handle_idle_generic(
                idle,
                index,
                planner_index,
                rows,
                limit=limit,
                on_tool=on_tool,
                on_command=on_command,
                on_schedule=on_schedule,
            )
        return (
            self._revisit_running_notices(idle, rows, session_id, on_command_notice) or progressed
        )

    def _revisit_running_notices(
        self,
        idle: IdleReplies,
        rows: Sequence[dict[str, object]],
        session_id: str | None,
        on_command_notice: Callable[[str, str], None],
    ) -> bool:
        progressed = False
        for index in tuple(idle._running_notice_rows):
            if index >= len(rows):
                continue
            row = rows[index]
            if row.get("status") == "RUNNING":
                continue
            del idle._running_notice_rows[index]
            progressed = True
            self._handle_idle_notice(index, row, session_id, on_command_notice)
        return progressed

    def _revisit_pending_launches(
        self,
        idle: IdleReplies,
        rows: Sequence[dict[str, object]],
        *,
        limit: int,
        on_tool: _IdleToolSink,
        on_command: Callable[[str, Mapping[str, object], str], None],
        on_schedule: Callable[[str, Mapping[str, object]], bool],
    ) -> bool:
        progressed = False
        for index, planner_index in tuple(idle._pending_launch_rows.items()):
            if index >= len(rows) or planner_index >= len(rows):
                continue
            row = rows[index]
            if PlannerRowCodec.launched_command(row) is not None:
                del idle._pending_launch_rows[index]
                progressed = True
                self._handle_idle_generic(
                    idle,
                    index,
                    planner_index,
                    rows,
                    limit=limit,
                    on_tool=on_tool,
                    on_command=on_command,
                    on_schedule=on_schedule,
                )
            elif row.get("status") in _TERMINAL_GENERIC_STATUSES:
                del idle._pending_launch_rows[index]
                progressed = True
        return progressed

    def _handle_idle_notice(
        self,
        index: int,
        row: dict[str, object],
        session_id: str | None,
        on_command_notice: Callable[[str, str], None],
    ) -> None:
        if session_id is None:
            return
        notice = BackgroundNotice.from_record(row, index)
        if (
            notice is not None
            and notice.cause is HarnessCause.BACKGROUND_TASK
            and notice.sender.startswith(session_id + "/task-")
        ):
            on_command_notice(notice.sender, notice.prompt)

    def _handle_idle_generic(
        self,
        idle: IdleReplies,
        index: int,
        planner_index: int,
        rows: Sequence[dict[str, object]],
        *,
        limit: int,
        on_tool: _IdleToolSink,
        on_command: Callable[[str, Mapping[str, object], str], None],
        on_schedule: Callable[[str, Mapping[str, object]], bool],
    ) -> None:
        planner = rows[planner_index]
        row = rows[index]
        status = row.get("status")
        call = _paired_call(planner, row)
        if call is None:
            if status not in _TERMINAL_GENERIC_STATUSES:
                idle._running_progress_rows[index] = None
                _trim_dict(idle._running_progress_rows, limit)
            return
        name = call.get("name")
        raw_args = call.get("args")
        args = dict(raw_args) if is_object_dict(raw_args) else {}
        raw_content = row.get("content")
        content = raw_content if isinstance(raw_content, str) else ""
        if name in (SCHEDULE_TOOL, RUN_COMMAND_TOOL):
            task_id = PlannerRowCodec.launched_command(row)
            if task_id is None:
                if status not in _TERMINAL_GENERIC_STATUSES:
                    idle._pending_launch_rows[index] = planner_index
                    _trim_dict(idle._pending_launch_rows, limit)
                return
            if name == SCHEDULE_TOOL:
                _ = on_schedule(task_id, args)
            else:
                on_command(task_id, args, content)
                idle._running_command_rows[index] = (planner_index, task_id)
                _trim_dict(idle._running_command_rows, limit)
            return
        if name not in (INVOKE_SUBAGENT, MANAGE_TASK_TOOL, MANAGE_SUBAGENTS, SEND_MESSAGE):
            if status not in _TERMINAL_GENERIC_STATUSES:
                idle._running_progress_rows[index] = None
                _trim_dict(idle._running_progress_rows, limit)
            return
        if status not in _TERMINAL_GENERIC_STATUSES:
            idle._running_tool_rows[index] = planner_index
            _trim_dict(idle._running_tool_rows, limit)
            return
        self._dispatch_idle_terminal_tool(
            index=index,
            name=name,
            args=args,
            row=row,
            call=call,
            content=content,
            status=status,
            on_tool=on_tool,
        )

    @staticmethod
    def _dispatch_idle_terminal_tool(
        *,
        index: int,
        name: object,
        args: dict[str, object],
        row: dict[str, object],
        call: Mapping[str, object],
        content: str,
        status: object,
        on_tool: _IdleToolSink,
    ) -> None:
        turn_id = f"idle:{index}"
        if name == INVOKE_SUBAGENT:
            if status == "DONE" and (child_id := addressed_child(row, call)) is not None:
                stripped = _strip_stamps(content)
                on_tool(ToolUse(turn_id, child_id, INVOKE_SUBAGENT, args), include_schedules=False)
                on_tool(
                    ToolResult(turn_id, child_id, is_error=False, content=stripped),
                    include_schedules=False,
                )
            return
        tool_id = f"transcript:{index}"
        is_error = status in ("ERROR", "INVALID", "CANCELED", "CANCELLED")
        include_schedules = name == MANAGE_TASK_TOOL
        on_tool(ToolUse(turn_id, tool_id, str(name), args), include_schedules=include_schedules)
        on_tool(
            ToolResult(turn_id, tool_id, is_error=is_error, content=_strip_stamps(content)),
            include_schedules=include_schedules,
        )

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
        emit: Callable[[ArpEvent], None],
        *,
        limit: int,
        on_command: Callable[[str, Mapping[str, object], str], None] | None = None,
        on_command_done: Callable[[str], None] | None = None,
        on_schedule: Callable[[str, Mapping[str, object]], bool] | None = None,
    ) -> tuple[tuple[int, BackgroundNotice], ...]:
        if rows is not None:
            self._observe_parent_rows(
                turn,
                rows[turn.transcript_offset :],
                emit,
                on_command,
                on_command_done,
                on_schedule,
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
        emit: Callable[[ArpEvent], None],
        on_command: Callable[[str, Mapping[str, object], str], None] | None = None,
        on_command_done: Callable[[str], None] | None = None,
        on_schedule: Callable[[str, Mapping[str, object]], bool] | None = None,
    ) -> None:
        start = turn.parent_rows_seen
        turn.parent_rows_seen = max(start, len(parent_rows))
        for call, result in parent_spawns(parent_rows, turn_id=turn.ticket.turn_id):
            if call.tool_use_id not in turn.announced_spawns:
                turn.announced_spawns.add(call.tool_use_id)
                emit(call)
                emit(result)
        self._observe_parent_commands(turn, parent_rows, on_command, on_command_done)
        if on_schedule is not None:
            for task_id, _, args, _ in parent_schedule_tasks(parent_rows):
                if task_id not in turn.announced_schedules and on_schedule(task_id, args):
                    turn.announced_schedules.add(task_id)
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
        if self.home is None:
            return []
        directory = (
            self.home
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


def _reset_idle_cursor(idle: IdleReplies, length: int, file_id: tuple[int, int] | None) -> None:
    idle._running_command_rows.clear()
    idle._running_tool_rows.clear()
    idle._running_progress_rows.clear()
    idle._pending_launch_rows.clear()
    idle._running_notice_rows.clear()
    idle._activity_planner_index = None
    idle._activity_planner_status = None
    idle.activity_offset = length
    idle._activity_file_id = file_id


def _revisit_running_commands(
    idle: IdleReplies,
    rows: Sequence[dict[str, object]],
    on_command_done: Callable[[str], None],
) -> bool:
    progressed = False
    for index, (planner_index, task_id) in tuple(idle._running_command_rows.items()):
        if index >= len(rows) or planner_index >= len(rows):
            continue
        row = rows[index]
        if row.get("status") not in _TERMINAL_GENERIC_STATUSES:
            continue
        del idle._running_command_rows[index]
        progressed = True
        for completed in parent_completed_commands((rows[planner_index], row), {task_id}):
            on_command_done(completed)
    return progressed


def _revisit_planner_status(idle: IdleReplies, rows: Sequence[dict[str, object]]) -> bool:
    planner_index = idle._activity_planner_index
    if planner_index is None or planner_index >= len(rows):
        return False
    planner_status = rows[planner_index].get("status")
    if planner_status == idle._activity_planner_status:
        return False
    idle._activity_planner_status = planner_status
    return True


def _revisit_progress_rows(idle: IdleReplies, rows: Sequence[dict[str, object]]) -> bool:
    progressed = False
    for index in tuple(idle._running_progress_rows):
        if index >= len(rows):
            continue
        if rows[index].get("status") in _TERMINAL_GENERIC_STATUSES:
            del idle._running_progress_rows[index]
            progressed = True
    return progressed


def _trim_dict[K, V](mapping: dict[K, V], limit: int) -> None:
    cap = max(1, limit)
    while len(mapping) > cap:
        del mapping[next(iter(mapping))]
