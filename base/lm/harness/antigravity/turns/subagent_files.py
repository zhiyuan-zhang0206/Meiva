from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from base.api_contracts.harness.arp.events import ArpEvent
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.mapping import (
    BackgroundNotice,
    ChildLookup,
    Frame,
    NativeReply,
    OutputProjection,
)
from base.lm.harness.antigravity.subagents import (
    Child,
    parent_spawns,
    parse_child,
)
from base.lm.harness.antigravity.transcript.snapshot import (
    IncrementalTranscriptReader,
    TranscriptSnapshot,
    transcript_path,
)
from base.lm.harness.antigravity.turns.foreground import PromptTurn
from base.lm.harness.session.transcript.record_file import RecordFile, RecordPrefix
from base.log import logger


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
        if not self._resolve_startup_prefix(transcript, watch_record=watch_record):
            return None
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
        return True

    def changed(
        self, session_id: str | None, *, home: Path | None, projecting: bool
    ) -> TranscriptSnapshot | None:
        if session_id is None or not (self.pending or projecting):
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
    ) -> tuple[OutputProjection | None, tuple[NativeReply, ...], bool] | None:
        idle.reader = self.reader
        current = idle.replay(
            projection,
            session_id,
            self,
            home=self.home,
            watch_record=self.watch_record,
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

    @staticmethod
    def emit_parent_spawns(
        turn: PromptTurn, rows: Sequence[dict[str, object]], emit: Callable[[ArpEvent], None]
    ) -> None:
        for call, result in parent_spawns(
            rows[turn.transcript_offset :], turn_id=turn.ticket.turn_id
        ):
            if call.tool_use_id not in turn.announced_spawns:
                turn.announced_spawns.add(call.tool_use_id)
                emit(call)
                emit(result)

    def has_children(self, conversation_id: str | None) -> bool:
        return conversation_id is not None and bool(self._children(conversation_id))

    def is_child(self, conversation_id: str, child_id: str) -> bool:
        return any(child.conversation_id == child_id for child in self._children(conversation_id))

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
