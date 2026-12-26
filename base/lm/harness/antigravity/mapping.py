from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Protocol, TypeGuard

from base.api_contracts.harness.arp.events import (
    AssistantText,
    HarnessCause,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
    Usage,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.antigravity.subagents import INVOKE_SUBAGENT, addressed_child
from base.lm.harness.antigravity.transcript import (
    AGY_FAILED_STATUSES,
)
from base.lm.harness.antigravity.transcript import snapshot as transcript_snapshot
from base.lm.harness.antigravity.transcript.input_store import ROW_KEY, row_input_key
from base.lm.harness.antigravity.wire.acp import (
    Evidence,
    PlannerRowCodec,
    ToolCall,
    UnrecognisedError,
    classify_system_message,
    content_text,
    planner_block_key,
)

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
    bound_input: bool = False
    extra_notices: tuple[BackgroundNotice, ...] = ()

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
    bound_input: bool = False
    input_index: int = -1
    background: BackgroundNotice | None = None
    notice_boundary: ForegroundBoundary | None = None
    boundary: ForegroundBoundary | None = None
    foreground_senders: set[str] | None = None
    _calls: dict[int, object] = field(default_factory=dict[int, object])
    _planner_step: object = _MISSING_STEP
    notice_carried: bool = False
    _cli_turn_open: bool = False
    _cli_pending_failure: bool = False
    _extra_notices: list[BackgroundNotice] = field(default_factory=list)

    def on_user_input(self, index: int, row: Frame) -> BackgroundNotice | None:
        prev_foreground = self.foreground
        prev_boundary = self.boundary
        crossed = (
            prev_boundary if prev_boundary is not None and index >= prev_boundary.next_row else None
        )
        self.input_index = index
        self.foreground = row_input_key(row, self.keys)
        native_binding = (row.get(ROW_KEY), row.get("source"), row.get("status"))
        self.bound_input = self.foreground is not None and native_binding == (
            self.foreground,
            "USER_EXPLICIT",
            "DONE",
        )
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
        self._cli_turn_open = False
        self._cli_pending_failure = False
        self._extra_notices.clear()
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
        if self._cli_turn_open and self.background is not None and not self._cli_pending_failure:
            # Stay anchored to the opening notice so NativeReply.record_start matches agy_ledger's
            # `agy-background:<offset>` span while still delivering later notices to background state.
            self._extra_notices.append(notice)
            return None
        self.background = notice
        self.notice_boundary = self.boundary
        self.notice_carried = False
        self._extra_notices.clear()
        self._cli_pending_failure = False
        self._cli_turn_open = self.foreground is None or (
            self.boundary is not None and notice.index >= self.boundary.next_row
        )
        return notice

    def on_failure(self) -> None:
        if self._cli_turn_open:
            self._cli_pending_failure = True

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
        self._cli_pending_failure = False
        self._planner_step = row.get("step_index", _MISSING_STEP)
        calls = row.get("tool_calls")
        if (
            self.foreground_senders is not None
            and self.background is None
            and is_object_list(calls)
        ):
            self._calls.update(enumerate(calls))
        planner = PlannerRow(
            index,
            row,
            self.foreground,
            self.background,
            self.input_index,
            self.bound_input,
            tuple(self._extra_notices) if self._cli_turn_open else (),
        )
        if self._cli_turn_open and planner.final:
            self._cli_turn_open = False
            self._extra_notices.clear()
        return planner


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
        elif kind == "ERROR_MESSAGE":
            cursor.on_failure()
        elif (
            kind == "SYSTEM_MESSAGE"
            and (notice := BackgroundNotice.from_record(row, index)) is not None
        ):
            if (emitted := cursor.on_notice(notice)) is not None:
                yield emitted
        elif kind == "PLANNER_RESPONSE":
            status = row.get("status")
            if status == "DONE":
                yield cursor.on_planner(index, row)
            elif status in AGY_FAILED_STATUSES:
                cursor.on_failure()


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
    direct_reply: bool = False
    record_input_key: str | None = None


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
        extra_by_notice: dict[BackgroundNotice, dict[int, BackgroundNotice]] = {}
        unresolved: set[int] = set()
        for step in self.steps(transcript.rows):
            notice = step.notice
            if notice is None or notice.index in self._answered_at:
                continue
            owner = self._route(step)
            if owner is None:
                unresolved.add(notice.index)
            if owner != notice:
                continue
            pending.setdefault(notice, []).append(step)
            if step.extra_notices:
                extras = extra_by_notice.setdefault(notice, {})
                for extra in step.extra_notices:
                    _ = extras.setdefault(extra.index, extra)
            if step.final:
                span = tuple(pending.pop(notice))
                extras = extra_by_notice.pop(notice, {})
                owned = any(n.belongs_to(session_id, subagents) for n in (notice, *extras.values()))
                if owned == deferring:
                    continue
                self._answered_at[notice.index] = step.index
                reply = NativeReply(
                    notice,
                    transcript.offsets[self.offset + notice.index],
                    transcript.offsets[self.offset + step.index],
                    span,
                    incomplete_span=notice.index in unresolved,
                    notice_row=self.offset + notice.index,
                    extra_notices=tuple(extras.values()),
                    extra_notice_rows=tuple(self.offset + extra_index for extra_index in extras),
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
            elif (
                event.final
                and isinstance(owner := self._route(event), BackgroundNotice)
                and owner.index not in self._answered_at
            ):
                notices.add(owner)
                notices.update(event.extra_notices)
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
            key = (
                owner.input_key if step.bound_input and step.row.get("source") == "MODEL" else None
            )
            owner = replace(owner, evidence=evidence, record_input_key=key)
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
                direct_reply = name == "content" and len(options) == 1 and step.notice is None
                return replace(owner, evidence=evidence, direct_reply=direct_reply), indices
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


@dataclass(frozen=True, slots=True)
class NativeReply:
    notice: BackgroundNotice
    record_start: int
    record_reply: int
    steps: Sequence[PlannerRow]
    incomplete_span: bool = False
    notice_row: int | None = None
    extra_notices: tuple[BackgroundNotice, ...] = ()
    extra_notice_rows: tuple[int, ...] = ()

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
class ToolUpdates:
    calls: dict[str, ToolCall] = field(default_factory=dict[str, ToolCall])

    def __contains__(self, tool_id: str) -> bool:
        return tool_id in self.calls

    def clear(self) -> None:
        self.calls.clear()

    def update(
        self,
        frame: dict[str, object],
        turn_id: str | None,
        *,
        block: str | None = None,
        input_key: str | None = None,
    ) -> Iterator[ToolUse | ToolResult]:
        tool_id = frame.get("toolCallId")
        if not isinstance(tool_id, str) or frame.get("name") == INVOKE_SUBAGENT:
            return
        call = self.calls.get(tool_id)
        if call is None:
            if turn_id is None or frame.get("sessionUpdate") != "tool_call":
                return
            call = ToolCall.from_update(
                frame, turn_id=turn_id, tool_id=tool_id, block=block, input_key=input_key
            )
            self.calls[tool_id] = call
            yield call.use
        if (result := call.result(frame)) is not None:
            del self.calls[tool_id]
            yield result

    def cancel(self, turn_id: str) -> Iterator[ToolResult]:
        for tool_id, call in tuple(self.calls.items()):
            if call.use.turn_id == turn_id:
                del self.calls[tool_id]
                yield ToolResult(
                    turn_id, tool_id, is_error=True, content="Cancelled", block=call.use.block
                )
