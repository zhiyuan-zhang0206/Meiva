from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol, TypeGuard

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.antigravity.acp import (
    Evidence,
    PlannerRowCodec,
    UnrecognisedError,
    classify_system_message,
    content_text,
    planner_block_key,
)
from base.lm.harness.antigravity.subagents import addressed_child
from base.lm.harness.antigravity.transcript import snapshot as transcript_snapshot
from base.lm.harness.antigravity.transcript.input_store import row_input_key
from base.lm.harness.events import (
    AssistantText,
    HarnessCause,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
    Usage,
)
from base.lm.harness.session.transcript.record_file import RecordFile, RecordPrefix

Frame = dict[str, object]
_MISSING_STEP = object()

text_update = PlannerRowCodec.text_update
has_planner_tokens = PlannerRowCodec.has_tokens
planner_tokens = PlannerRowCodec.tokens
planner_step_usage = PlannerRowCodec.step_usage


@dataclass(frozen=True, slots=True)
class PlannerRow:
    index: int
    row: dict[str, object]
    input_key: str | None
    notice: BackgroundNotice | None
    input_index: int

    @property
    def carries_notice(self) -> bool:
        return self.notice is not None and self.notice.index < self.input_index

    @property
    def final(self) -> bool:
        text = self.row.get("content")
        return isinstance(text, str) and bool(text.strip()) and not self.row.get("tool_calls")

    @property
    def blank_reply(self) -> bool:
        text = self.row.get("content")
        return not self.row.get("tool_calls") and (
            text is None or (isinstance(text, str) and not text.strip())
        )

    @property
    def terminal(self) -> bool:
        tokens = self.row.get("output_tokens")
        return self.final or (self.blank_reply and type(tokens) is int and tokens == 0)


@dataclass(slots=True)
class _AttributionCursor:
    keys: Sequence[str]
    boundaries: Mapping[str, ForegroundBoundary]
    answered_at: Mapping[int, int]
    carry_scheduled_notices: bool
    foreground: str | None = None
    input_index: int = -1
    background: BackgroundNotice | None = None
    notice_boundary: ForegroundBoundary | None = None
    boundary: ForegroundBoundary | None = None
    foreground_senders: set[str] | None = None
    _calls: dict[int, object] = field(default_factory=dict[int, object])
    _planner_step: object = _MISSING_STEP
    notice_carried: bool = False

    def on_user_input(self, index: int, row: Frame) -> BackgroundNotice | None:
        prev_foreground = self.foreground
        prev_boundary = self.boundary
        crossed = (
            prev_boundary if prev_boundary is not None and index >= prev_boundary.next_row else None
        )
        self.input_index = index
        self.foreground = row_input_key(row, self.keys)
        self.boundary = self.boundaries.get(self.foreground or "")
        if self.foreground is None:
            self.foreground_senders = None
            self._calls.clear()
        elif self.foreground_senders is None or crossed is not None:
            self.foreground_senders = set()
            self._calls.clear()
        effective = crossed if crossed is not None else self._crossed_notice_boundary(index)
        self.background = _carry_notice(
            self.background,
            effective,
            self.answered_at,
            index,
            carry_scheduled_notices=self.carry_scheduled_notices,
            notice_carried=self.notice_carried,
        )
        if self.background is None:
            self.notice_boundary = None
            self.notice_carried = False
        elif crossed is not None:
            self.notice_boundary = crossed if crossed.degraded else None
            self.notice_carried = True
        elif prev_foreground is None:
            self.notice_carried = True
        return self.background

    def _crossed_notice_boundary(self, index: int) -> ForegroundBoundary | None:
        if (
            self.notice_boundary is not None
            and self.notice_boundary.degraded
            and index >= self.notice_boundary.next_row
        ):
            return self.notice_boundary
        return None

    def on_notice(self, notice: BackgroundNotice) -> BackgroundNotice | None:
        if notice.belongs_to_open_foreground(self.foreground_senders, self.boundary):
            return None
        self.background = notice
        self.notice_boundary = self.boundary
        self.notice_carried = False
        return notice

    def on_result(self, row: Frame) -> None:
        if self.foreground_senders is None or row.get("source") != "MODEL":
            return
        call = self._take_call(row.get("step_index", _MISSING_STEP))
        sender = PlannerRowCodec.launched_command(row) or addressed_child(row, call)
        if sender is not None:
            self.foreground_senders.add(sender)

    def _take_call(self, row_step: object) -> Frame | None:
        planner_step = self._planner_step
        if any(
            step is not _MISSING_STEP and not _valid_step(step) for step in (planner_step, row_step)
        ):
            return None
        offset = (
            row_step - planner_step - 1
            if _valid_step(row_step) and _valid_step(planner_step)
            else next(iter(self._calls), -1)
        )
        call = self._calls.pop(offset, None)
        return call if is_object_dict(call) else None

    def on_planner(self, index: int, row: Frame) -> PlannerRow:
        self._calls.clear()
        self._planner_step = row.get("step_index", _MISSING_STEP)
        calls = row.get("tool_calls")
        if (
            self.foreground_senders is not None
            and self.background is None
            and is_object_list(calls)
        ):
            self._calls.update(enumerate(calls))
        return PlannerRow(index, row, self.foreground, self.background, self.input_index)


def _valid_step(value: object) -> TypeGuard[int]:
    return type(value) is int and value >= 0


def planner_rows(
    rows: Sequence[Frame],
    keys: Sequence[str],
    *,
    boundaries: Mapping[str, ForegroundBoundary] | None = None,
    answered_at: Mapping[int, int] | None = None,
    carry_scheduled_notices: bool = False,
) -> Iterator[PlannerRow]:
    for event in _attribution_events(
        rows,
        keys,
        boundaries or {},
        answered_at or {},
        carry_scheduled_notices=carry_scheduled_notices,
    ):
        if isinstance(event, PlannerRow):
            yield event


def _attribution_events(
    rows: Sequence[Frame],
    keys: Sequence[str],
    boundaries: Mapping[str, ForegroundBoundary],
    answered_at: Mapping[int, int],
    *,
    carry_scheduled_notices: bool,
) -> Iterator[PlannerRow | BackgroundNotice | None]:
    cursor = _AttributionCursor(keys, boundaries, answered_at, carry_scheduled_notices)
    for index, row in enumerate(rows):
        kind = row.get("type")
        if kind == "USER_INPUT":
            yield cursor.on_user_input(index, row)
        elif kind == "GENERIC":
            cursor.on_result(row)
        elif (
            kind == "SYSTEM_MESSAGE"
            and (notice := BackgroundNotice.from_record(row, index)) is not None
        ):
            if (emitted := cursor.on_notice(notice)) is not None:
                yield emitted
        elif kind == "PLANNER_RESPONSE" and row.get("status") == "DONE":
            yield cursor.on_planner(index, row)


def _carry_notice(
    notice: BackgroundNotice | None,
    boundary: ForegroundBoundary | None,
    answered_at: Mapping[int, int],
    marker_index: int,
    *,
    carry_scheduled_notices: bool,
    notice_carried: bool = False,
) -> BackgroundNotice | None:
    if notice is None or answered_at.get(notice.index, marker_index) < marker_index:
        return None
    if carry_scheduled_notices and notice.cause is HarnessCause.SCHEDULED_WAKE:
        if boundary is not None and not boundary.degraded and notice_carried:
            return None
        return notice
    return notice if boundary is not None and boundary.degraded else None


class ChildLookup(Protocol):
    def is_child(self, conversation_id: str, child_id: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class BackgroundNotice:
    sender: str
    prompt: str
    index: int
    cause: HarnessCause

    def belongs_to_open_foreground(
        self, senders: set[str] | None, boundary: ForegroundBoundary | None
    ) -> bool:
        return (
            senders is not None
            and self.sender in senders
            and (boundary is None or self.index < boundary.next_row)
        )

    def belongs_to(self, session_id: str | None, subagents: ChildLookup | None = None) -> bool:
        if session_id is None:
            return False
        return self.sender.startswith(session_id + "/task-") or (
            subagents is not None and subagents.is_child(session_id, self.sender)
        )

    @classmethod
    def from_record(cls, row: dict[str, object], index: int) -> BackgroundNotice | None:
        if row.get("type") != "SYSTEM_MESSAGE" or row.get("status") not in ("DONE", None):
            return None
        content = row.get("content")
        if not isinstance(content, str):
            return None
        try:
            notice = classify_system_message(content)
        except UnrecognisedError:
            return None
        return cls(notice.sender, notice.text, index, notice.cause) if notice else None


@dataclass(frozen=True, slots=True)
class ProjectedFrame:
    frame: dict[str, object]
    input_key: str | None
    notice: BackgroundNotice | None
    reply: str = ""
    text_finished: bool = False
    evidence: Evidence | None = None

    def native_notice(
        self, session_id: str | None, subagents: ChildLookup | None = None
    ) -> BackgroundNotice | None:
        if self.reply and self.notice is not None and self.notice.belongs_to(session_id, subagents):
            return self.notice
        return None


@dataclass(frozen=True, slots=True)
class ForegroundBoundary:
    next_row: int
    accounted: bool
    cancelled: bool
    degraded: bool

    def excludes(self, step: PlannerRow, notice: BackgroundNotice) -> bool:
        tokens = step.row.get("input_tokens")
        if notice.index >= self.next_row:
            return True
        if step.index < self.next_row:
            return False
        if self.degraded:
            return True
        if self.cancelled:
            return step.final
        return self.accounted and type(tokens) is int and tokens > 0


@dataclass(slots=True)
class OutputProjection:
    offset: int
    fences_replay: bool = False
    keys: list[str] = field(default_factory=list[str])
    pending: deque[Frame] = field(default_factory=deque[Frame])
    confirmed: set[int] = field(default_factory=set[int])
    excluded: set[int] = field(default_factory=set[int])
    _native_echoes: set[Evidence] = field(default_factory=set[Evidence])
    _native_prefix: tuple[Frame, int] | None = None
    _answered_at: dict[int, int] = field(default_factory=dict[int, int])
    _boundaries: dict[str, ForegroundBoundary] = field(
        default_factory=dict[str, ForegroundBoundary]
    )
    seen: set[Evidence] = field(default_factory=set[Evidence])
    _tool_owners: dict[str, ProjectedFrame] = field(default_factory=dict[str, ProjectedFrame])

    def owns(self, step: PlannerRow) -> bool:
        return step.input_key is not None and (step.notice is None or step.index in self.confirmed)

    def steps(self, rows: Sequence[Frame]) -> tuple[PlannerRow, ...]:
        return tuple(
            planner_rows(
                rows[self.offset :],
                self.keys,
                boundaries=self._boundaries,
                answered_at=self._answered_at,
                carry_scheduled_notices=True,
            )
        )

    def confirm_span(self, span: Sequence[PlannerRow], candidates: Sequence[PlannerRow]) -> None:
        selected = {step.index for step in span}
        self.confirmed.update(selected)
        self.excluded.update(step.index for step in candidates if step.index not in selected)

    def close_foreground(
        self,
        keys: Sequence[str],
        row_count: int,
        *,
        accounted: bool,
        cancelled: bool = False,
        degraded: bool = False,
    ) -> None:
        boundary = ForegroundBoundary(row_count - self.offset, accounted, cancelled, degraded)
        self._boundaries.update(dict.fromkeys(keys, boundary))

    def _route(self, step: PlannerRow) -> str | BackgroundNotice | None:
        if self.owns(step):
            return step.input_key
        notice = step.notice
        if notice is None:
            return None
        boundary = self._boundaries.get(step.input_key) if step.input_key is not None else None
        if step.input_key is None or step.index in self.excluded:
            return notice
        return notice if boundary is not None and boundary.excludes(step, notice) else None

    def background_replies(
        self,
        transcript: transcript_snapshot.TranscriptSnapshot,
        session_id: str | None,
        subagents: ChildLookup | None,
    ) -> Iterator[NativeReply]:
        deferring = subagents is None
        pending: dict[BackgroundNotice, list[PlannerRow]] = {}
        unresolved: set[int] = set()
        for step in self.steps(transcript.rows):
            notice = step.notice
            if notice is None or notice.index in self._answered_at:
                continue
            owned = notice.belongs_to(session_id, subagents)
            if owned == deferring:
                continue
            owner = self._route(step)
            if owner is None:
                unresolved.add(notice.index)
            if owner != notice:
                continue
            span = pending.setdefault(notice, [])
            span.append(step)
            if step.final:
                self._answered_at[notice.index] = step.index
                reply = NativeReply(
                    notice,
                    transcript.offsets[self.offset + notice.index],
                    transcript.offsets[self.offset + step.index],
                    tuple(pending.pop(notice)),
                    incomplete_span=notice.index in unresolved,
                    notice_row=self.offset + notice.index,
                )
                self._native_echoes.update(e for e in reply.echo_evidence() if e not in self.seen)
                yield reply

    @property
    def has_undrained_native(self) -> bool:
        return bool(self._native_echoes)

    def retain_native_prefix(self, rows: Sequence[Frame]) -> None:
        raw = "".join(
            content_text(frame.get("content"))
            for frame in self.pending
            if frame.get("sessionUpdate") == "agent_message_chunk"
        )
        prefix = _echo_text(raw)
        saved = self._native_prefix
        anchored = saved[1] if saved and self.pending and self.pending[0] is saved[0] else None
        matching = (
            index
            for index, field, _ in self._native_echoes
            if field == "content"
            and (anchored is None or anchored == index)
            and self.offset + index < len(rows)
            and _proper_echo_prefix(rows[self.offset + index].get(field), prefix)
        )
        self.pending.clear()
        self._native_prefix = None
        if prefix and (index := min(matching, default=None)) is not None:
            frame = text_update(raw)
            self.pending.append(frame)
            self._native_prefix = (frame, index)

    def pending_notices(self, rows: Sequence[Frame]) -> set[BackgroundNotice]:
        notices: set[BackgroundNotice] = set()
        latest = None
        for event in _attribution_events(
            rows[self.offset :],
            self.keys,
            self._boundaries,
            self._answered_at,
            carry_scheduled_notices=True,
        ):
            if event is None or isinstance(event, BackgroundNotice):
                latest = event
            elif event.final and isinstance(owner := self._route(event), BackgroundNotice):
                notices.add(owner)
        if latest is not None:
            notices.add(latest)
        return {notice for notice in notices if notice.index not in self._answered_at}

    def expects_tool(self, tool_id: object) -> bool:
        return isinstance(tool_id, str) and (
            tool_id in self._tool_owners
            or any(item.get("toolCallId") == tool_id for item in self.pending)
        )

    def project(self, rows: Sequence[Frame], *, idle: bool = False) -> Iterator[ProjectedFrame]:
        steps = self.steps(rows)
        while count := len(self.pending):
            yield from self._project_pass(steps, idle=idle, interleave=False)
            if len(self.pending) == count:
                yield from self._project_pass(steps, idle=idle, interleave=True)
            if len(self.pending) == count:
                return

    def _project_pass(
        self, steps: Sequence[PlannerRow], *, idle: bool, interleave: bool
    ) -> Iterator[ProjectedFrame]:
        consumed: set[int] = set()
        frames = list(self.pending)
        for index in range(len(frames)):
            if index in consumed:
                continue
            match = self._match(index, frames, consumed, steps, idle=idle, interleave=interleave)
            if match is not None:
                event, indices = match
                consumed.update(indices)
                yield event
        self.pending = deque(frame for i, frame in enumerate(frames) if i not in consumed)

    def _match(
        self,
        index: int,
        frames: Sequence[Frame],
        consumed: set[int],
        steps: Sequence[PlannerRow],
        *,
        idle: bool,
        interleave: bool,
    ) -> tuple[ProjectedFrame, tuple[int, ...]] | None:
        frame = frames[index]
        if idle and (saved := self._native_prefix) and frame is saved[0]:
            steps = tuple(step for step in steps if step.index == saved[1])
        kind = frame.get("sessionUpdate")
        tool_id = frame.get("toolCallId")
        if kind == "tool_call_update" and isinstance(tool_id, str):
            owner = self._tool_owners.get(tool_id)
            return (replace(owner, frame=frame), (index,)) if owner is not None else None
        if kind == "tool_call" and isinstance(tool_id, str):
            item = self._take_tool(frame, tool_id, steps)
            return (item, (index,)) if item is not None else None
        field_name = "thinking" if kind == "agent_thought_chunk" else "content"
        return self._take_text(
            index, frames, consumed, steps, field_name, idle=idle, interleave=interleave
        )

    def _owner(
        self, step: PlannerRow, frame: Frame, *, text_finished: bool = False
    ) -> ProjectedFrame | None:
        owner = self._route(step)
        if isinstance(owner, str):
            return ProjectedFrame(frame, owner, None, text_finished=text_finished)
        if owner is not None:
            reply = content_text(frame.get("content")) if text_finished and step.final else ""
            return ProjectedFrame(frame, None, owner, reply, text_finished)
        return None

    def _take_tool(
        self, frame: Frame, tool_id: str, steps: Sequence[PlannerRow]
    ) -> ProjectedFrame | None:
        matches = [
            (step, evidence)
            for step in steps
            for index, call in enumerate(PlannerRowCodec.tool_calls(step.row))
            if (evidence := (step.index, "tool", index)) not in self.seen
            and PlannerRowCodec.matches_call(frame, call)
        ]
        if not matches:
            return None
        step, evidence = matches[0]
        route = self._route(step)
        if len(matches) > 1 and (
            route is None or any(self._route(other) != route for other, _ in matches[1:])
        ):
            return None
        owner = self._owner(step, frame)
        if owner is not None:
            owner = replace(owner, evidence=evidence)
            self.seen.add(evidence)
            self._native_echoes.discard(evidence)
            self._tool_owners[tool_id] = owner
        return owner

    def _take_text(
        self,
        index: int,
        frames: Sequence[Frame],
        consumed: set[int],
        steps: Sequence[PlannerRow],
        name: str,
        *,
        idle: bool,
        interleave: bool,
    ) -> tuple[ProjectedFrame, tuple[int, ...]] | None:
        kind = frames[index].get("sessionUpdate")
        first = content_text(frames[index].get("content"))
        normal = _echo_text if idle else str.strip
        options = [
            (step, value.strip())
            for step in steps
            if (step.index, name, 0) not in self.seen
            and isinstance(value := step.row.get(name), str)
            and normal(value).startswith(normal(first))
        ]
        if not options:
            return None
        step, value = options[0]
        if not self._same_text_lane(step, options, idle=idle):
            return None
        indices = _text_chunks(
            index, first, value, frames, consumed, interleave=interleave, normal=normal
        )
        if indices:
            frame = {"sessionUpdate": kind, "content": {"type": "text", "text": value}}
            owner = self._owner(step, frame, text_finished=name == "content")
            if owner is not None:
                evidence = step.index, name, 0
                self.seen.add(evidence)
                self._native_echoes.discard(evidence)
                return replace(owner, evidence=evidence), indices
        return None

    def _same_text_lane(
        self, step: PlannerRow, options: Sequence[tuple[PlannerRow, str]], *, idle: bool
    ) -> bool:
        route = self._route(step)
        owners = {self._route(other) for other, _ in options}
        if idle:
            return all(isinstance(owner, BackgroundNotice) for owner in owners)
        return route is not None and owners == {route}


def _echo_text(text: str) -> str:
    return " ".join(text.split())


def _proper_echo_prefix(value: object, prefix: str) -> bool:
    expected = _echo_text(value) if isinstance(value, str) else ""
    return expected != prefix and expected.startswith(prefix)


def _text_chunks(
    index: int,
    first: str,
    expected: str,
    frames: Sequence[Frame],
    consumed: set[int],
    *,
    interleave: bool,
    normal: Callable[[str], str] = str.strip,
) -> tuple[int, ...]:
    expected = normal(expected)
    kind = frames[index].get("sessionUpdate")
    text = first
    indices = [index]
    for current in range(index + 1, len(frames)):
        if normal(text) == expected:
            return tuple(indices)
        if current in consumed or frames[current].get("sessionUpdate") != kind:
            continue
        candidate = text + content_text(frames[current].get("content"))
        if expected.startswith(normal(candidate)):
            text = candidate
            indices.append(current)
        elif not interleave:
            break
    return tuple(indices) if normal(text) == expected else ()


def corroborates_assistant_chunks(
    frames: Sequence[Frame], foreground: Sequence[str], detached: Sequence[str]
) -> bool:
    text_frames = {
        index for index, frame in enumerate(frames) if content_text(frame.get("content")).strip()
    }
    if not foreground or not text_frames:
        return False
    consumed: set[int] = set()
    cursor = 0
    for text in foreground:
        indices = _find_text_chunks(frames, text, consumed, start=cursor)
        if not indices:
            return False
        consumed.update(indices)
        cursor = indices[-1] + 1
    for text in detached:
        consumed.update(_find_text_chunks(frames, text, consumed))
    return text_frames <= consumed


def _find_text_chunks(
    frames: Sequence[Frame],
    expected: str,
    consumed: set[int],
    *,
    start: int = 0,
) -> tuple[int, ...]:
    for interleave in (False, True):
        for index in range(start, len(frames)):
            first = content_text(frames[index].get("content"))
            if index in consumed or not expected.startswith(first.strip()):
                continue
            indices = _text_chunks(index, first, expected, frames, consumed, interleave=interleave)
            if indices:
                return indices
    return ()


@dataclass(frozen=True, slots=True)
class NativeReply:
    notice: BackgroundNotice
    record_start: int
    record_reply: int
    steps: Sequence[PlannerRow]
    incomplete_span: bool = False
    notice_row: int | None = None

    @property
    def timer_prompt(self) -> str | None:
        return self.notice.prompt if self.notice.cause is HarnessCause.SCHEDULED_WAKE else None

    def echo_evidence(self) -> Iterator[Evidence]:
        for step in self.steps:
            for name in ("content", "thinking"):
                if isinstance(value := step.row.get(name), str) and value.strip():
                    yield step.index, name, 0
            for index, _ in enumerate(PlannerRowCodec.tool_calls(step.row)):
                yield step.index, "tool", index

    def events(
        self, turn_id: str, session_id: str | None, generation: int
    ) -> tuple[TurnStarted, AssistantText, TurnCompleted]:
        text = content_text({"type": "text", "text": self.steps[-1].row["content"]}).strip()
        steps = tuple(planner_tokens(step.row) for step in self.steps)
        complete_usage = all(has_planner_tokens(step.row) for step in self.steps)
        return (
            TurnStarted(
                turn_id,
                TurnOrigin.HARNESS,
                (),
                generation,
                cause=self.notice.cause,
                detail=self.notice.sender,
                record_start=self.record_start,
                record_reply=self.record_reply,
            ),
            AssistantText(turn_id, text, block=planner_block_key(self.record_reply, "content")),
            TurnCompleted(
                turn_id=turn_id,
                session_id=session_id,
                text=text,
                subtype="success",
                is_error=False,
                interrupted=False,
                stop_reason="end_turn",
                num_turns=len(self.steps),
                duration_ms=0,
                usage=sum(steps, Usage()),
                cost_usd=None,
                cumulative_cost_usd=None,
                permission_denials=(),
                steps=steps,
                generation=generation,
                usage_uncertain=self.incomplete_span or not complete_usage,
            ),
        )


@dataclass(slots=True)
class IdleReplies:
    offset: int
    max_buffered_events: int
    pending: bool = False
    startup_prefix: RecordPrefix | None = None
    reader: transcript_snapshot.IncrementalTranscriptReader | None = None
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
    ) -> tuple[OutputProjection, tuple[NativeReply, ...], bool] | None:
        if any(notice.belongs_to(session_id, subagents) for notice in self._unregistered):
            self._signature = None
        transcript = self.changed(session_id, home=home, projecting=projection is not None)
        if transcript is None:
            return None
        if self.startup_prefix is not None:
            prefix, self.startup_prefix = self.startup_prefix, None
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
    ) -> transcript_snapshot.TranscriptSnapshot | None:
        if not (self.pending or projecting) or session_id is None:
            return None
        path = transcript_snapshot.transcript_path(session_id, home=home)
        if path is None:
            return None
        signature = RecordFile(path).watch_signature()
        if signature is None or signature == self._signature:
            return None
        read = self.reader.read if self.reader else transcript_snapshot.TranscriptSnapshot.read
        transcript = read(path, prefix=self.startup_prefix)
        if transcript.file_id is None:
            return None
        self._signature = signature
        return transcript
