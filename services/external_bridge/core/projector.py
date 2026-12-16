from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from base.lm.harness.session import (
    AttachedRuntimeAdapter,
    ProjectedWorkStep,
    entries_to_work_steps,
    is_user_display_tool,
)
from base.lm.harness.session.transcript import Position, rows_after
from base.lm.harness.session.transcript.entries import (
    AgentText,
    AnyEntry,
    Failure,
    HumanInput,
    Interrupt,
    ToolCall,
    ToolResult,
    TurnEnd,
)

from .bridge_state import BridgeState

_MAX_READ_BYTES: Final[int] = 16 * 1024 * 1024


def _utc_iso(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class ProjectedFinalReply:
    turn_key: str
    inbox_id: int | None
    content: str
    operation_key: str


@dataclass(frozen=True, slots=True)
class ProjectionBatch:
    turn_key: str
    inbox_id: int | None
    steps: tuple[ProjectedWorkStep, ...]


@dataclass(frozen=True, slots=True)
class ProjectionResult:
    next_state: BridgeState
    batches: tuple[ProjectionBatch, ...]
    replies: tuple[ProjectedFinalReply, ...]
    consumed_inbox_ids: tuple[int, ...] = ()


@dataclass(slots=True)
class _TurnAccumulator:
    provider: str
    session_id: str
    auto_display_final: bool
    state: BridgeState
    pending_inbox_prompts: Mapping[int, str]
    batches: list[ProjectionBatch]
    replies: list[ProjectedFinalReply]
    current_entries: list[AnyEntry]
    current_turn_emitted: bool = False
    consumed_inbox_ids: list[int] = field(default_factory=list[int])
    _consumed_set: set[int] = field(default_factory=set[int])
    open_calls: dict[str, tuple[str, int | None, ProjectedWorkStep]] = field(
        default_factory=dict[str, tuple[str, int | None, ProjectedWorkStep]]
    )

    def _mark_consumed(self, inbox_id: int) -> None:
        if inbox_id not in self._consumed_set:
            self._consumed_set.add(inbox_id)
            self.consumed_inbox_ids.append(inbox_id)

    def _ensure_turn_key(self) -> str:
        if self.state.active_turn_key is not None:
            return self.state.active_turn_key
        next_counter = max(1, self.state.turn_counter + 1)
        turn_key = f"conv:{self.session_id}:turn:{next_counter}"
        self.state = replace(self.state, turn_counter=next_counter, active_turn_key=turn_key)
        return turn_key

    def _match_pending_inbox(self, content: str) -> int | None:
        normalized = content.strip()
        if not normalized:
            return None
        candidates: list[tuple[int, str]] = []
        for inbox_id, prompt_text in self.pending_inbox_prompts.items():
            stripped = prompt_text.strip()
            if stripped and inbox_id not in self._consumed_set:
                candidates.append((inbox_id, stripped))
        for inbox_id, prompt_text in candidates:
            if prompt_text == normalized:
                return inbox_id
        best_id: int | None = None
        best_len = 0
        for inbox_id, prompt_text in candidates:
            if prompt_text in normalized and len(prompt_text) > best_len:
                best_id = inbox_id
                best_len = len(prompt_text)
        return best_id

    def _collect_auto_replies(self, turn_key: str, tool_call_seqs: set[int]) -> None:
        if not self.auto_display_final or self.state.turn_used_display_tool:
            return
        for entry in self.current_entries:
            if not (
                isinstance(entry, AgentText)
                and entry.complete
                and entry.order.seq not in tool_call_seqs
                and entry.text.strip()
            ):
                continue
            op_key = f"bridge:{self.provider}:{self.session_id}:{entry.key}"
            if op_key in self.state.displayed_operation_keys:
                continue
            self.replies.append(
                ProjectedFinalReply(
                    turn_key=turn_key,
                    inbox_id=self.state.active_inbox_id,
                    content=entry.text.strip(),
                    operation_key=op_key,
                )
            )
            self.state = self.state.with_displayed_reply(op_key)

    def _settle_calls_by_ids(
        self,
        call_ids: list[str],
        *,
        ended_at: str | None,
        extra_batches: dict[tuple[str, int | None], list[ProjectedWorkStep]],
        steps_in_flush: list[ProjectedWorkStep] | None = None,
        flush_turn_key: str | None = None,
        flush_inbox_id: int | None = None,
    ) -> None:
        flush_indices = (
            {
                step.item_id: idx
                for idx, step in enumerate(steps_in_flush)
                if step.kind == "agent_code"
            }
            if steps_in_flush is not None
            else {}
        )
        for call_id in call_ids:
            found = self.open_calls.pop(call_id, None)
            if found is None:
                continue
            orig_turn_key, orig_inbox_id, open_step = found
            settled = replace(
                open_step,
                activity_pending=False,
                ended_at=open_step.ended_at or ended_at,
            )
            if (
                steps_in_flush is not None
                and orig_turn_key == flush_turn_key
                and orig_inbox_id == flush_inbox_id
                and open_step.item_id in flush_indices
            ):
                steps_in_flush[flush_indices[open_step.item_id]] = settled
            else:
                extra_batches.setdefault((orig_turn_key, orig_inbox_id), []).append(settled)

    def _settle_turn_calls(
        self,
        turn_key: str,
        *,
        ended_at: str | None,
        extra_batches: dict[tuple[str, int | None], list[ProjectedWorkStep]],
        steps_in_flush: list[ProjectedWorkStep] | None = None,
        flush_turn_key: str | None = None,
        flush_inbox_id: int | None = None,
    ) -> None:
        matching = [cid for cid, (tk, _, _) in self.open_calls.items() if tk == turn_key]
        self._settle_calls_by_ids(
            matching,
            ended_at=ended_at,
            extra_batches=extra_batches,
            steps_in_flush=steps_in_flush,
            flush_turn_key=flush_turn_key,
            flush_inbox_id=flush_inbox_id,
        )

    def _flush_empty(self, *, ending_turn: bool, end_at: str | None) -> None:
        if not (ending_turn and self.state.active_turn_key is not None):
            return
        closing: dict[tuple[str, int | None], list[ProjectedWorkStep]] = {}
        self._settle_turn_calls(self.state.active_turn_key, ended_at=end_at, extra_batches=closing)
        for (orig_turn, orig_inbox), settled_steps in closing.items():
            self.batches.append(
                ProjectionBatch(turn_key=orig_turn, inbox_id=orig_inbox, steps=tuple(settled_steps))
            )

    def _build_flush_steps(
        self, *, ending_turn: bool, end_at: str | None
    ) -> list[ProjectedWorkStep]:
        raw_steps = list(entries_to_work_steps(self.current_entries))
        if not ending_turn:
            return raw_steps
        return [
            replace(step, activity_pending=False, ended_at=step.ended_at or end_at)
            if step.kind == "agent_code" and step.activity_pending is True
            else step
            for step in raw_steps
        ]

    def _process_flush_entry(
        self,
        entry: AnyEntry,
        *,
        turn_key: str,
        flush_inbox_id: int | None,
        ending_turn: bool,
        steps: list[ProjectedWorkStep],
        step_by_key: dict[str, ProjectedWorkStep],
        tool_call_seqs: set[int],
        current_call_ids: set[str],
        settled_by_turn: dict[tuple[str, int | None], list[ProjectedWorkStep]],
    ) -> None:
        if isinstance(entry, ToolCall):
            tool_call_seqs.add(entry.order.seq)
            current_call_ids.add(entry.call_id)
            if is_user_display_tool(entry.name):
                self.state = replace(self.state, turn_used_display_tool=True)
                return
            matched = step_by_key.get(entry.key)
            if not ending_turn and matched is not None and matched.activity_pending is True:
                self.open_calls[entry.call_id] = (turn_key, flush_inbox_id, matched)
            else:
                _ = self.open_calls.pop(entry.call_id, None)
        elif isinstance(entry, ToolResult):
            if entry.call_id in current_call_ids:
                _ = self.open_calls.pop(entry.call_id, None)
                return
            self._settle_calls_by_ids(
                [entry.call_id],
                ended_at=_utc_iso(entry.at),
                extra_batches=settled_by_turn,
                steps_in_flush=steps,
                flush_turn_key=turn_key,
                flush_inbox_id=flush_inbox_id,
            )
        elif isinstance(entry, (TurnEnd, Interrupt, Failure)):
            self._settle_turn_calls(
                turn_key,
                ended_at=_utc_iso(entry.at),
                extra_batches=settled_by_turn,
                steps_in_flush=steps,
                flush_turn_key=turn_key,
                flush_inbox_id=flush_inbox_id,
            )

    def _settle_on_turn_boundary(
        self,
        *,
        turn_key: str,
        flush_inbox_id: int | None,
        ending_turn: bool,
        end_at: str | None,
        steps: list[ProjectedWorkStep],
        tool_call_seqs: set[int],
        settled_by_turn: dict[tuple[str, int | None], list[ProjectedWorkStep]],
    ) -> None:
        if ending_turn:
            self._settle_turn_calls(
                turn_key,
                ended_at=end_at,
                extra_batches=settled_by_turn,
                steps_in_flush=steps,
                flush_turn_key=turn_key,
                flush_inbox_id=flush_inbox_id,
            )
            return
        for entry in self.current_entries:
            if (
                isinstance(entry, AgentText)
                and entry.complete
                and entry.order.seq not in tool_call_seqs
            ):
                self._settle_turn_calls(
                    turn_key,
                    ended_at=_utc_iso(entry.at),
                    extra_batches=settled_by_turn,
                    steps_in_flush=steps,
                    flush_turn_key=turn_key,
                    flush_inbox_id=flush_inbox_id,
                )

    def flush(self, *, ending_turn: bool = False, end_at: str | None = None) -> None:
        if not self.current_entries:
            self._flush_empty(ending_turn=ending_turn, end_at=end_at)
            return
        if not self.state.active_turn_started:
            self.state = replace(self.state, active_turn_started=True)
        turn_key = self._ensure_turn_key()
        steps = self._build_flush_steps(ending_turn=ending_turn, end_at=end_at)
        step_by_key = {step.item_id: step for step in steps if step.kind == "agent_code"}
        tool_call_seqs: set[int] = set()
        current_call_ids: set[str] = set()
        settled_by_turn: dict[tuple[str, int | None], list[ProjectedWorkStep]] = {}
        flush_inbox_id = self.state.active_inbox_id
        for entry in self.current_entries:
            self._process_flush_entry(
                entry,
                turn_key=turn_key,
                flush_inbox_id=flush_inbox_id,
                ending_turn=ending_turn,
                steps=steps,
                step_by_key=step_by_key,
                tool_call_seqs=tool_call_seqs,
                current_call_ids=current_call_ids,
                settled_by_turn=settled_by_turn,
            )
        self._settle_on_turn_boundary(
            turn_key=turn_key,
            flush_inbox_id=flush_inbox_id,
            ending_turn=ending_turn,
            end_at=end_at,
            steps=steps,
            tool_call_seqs=tool_call_seqs,
            settled_by_turn=settled_by_turn,
        )
        same_turn_settled = settled_by_turn.pop((turn_key, flush_inbox_id), [])
        for (orig_turn, orig_inbox), settled_steps in settled_by_turn.items():
            self.batches.append(
                ProjectionBatch(turn_key=orig_turn, inbox_id=orig_inbox, steps=tuple(settled_steps))
            )
        combined_steps = (*same_turn_settled, *steps)
        if combined_steps:
            self.batches.append(
                ProjectionBatch(turn_key=turn_key, inbox_id=flush_inbox_id, steps=combined_steps)
            )
            self.current_turn_emitted = True
        self._collect_auto_replies(turn_key, tool_call_seqs)
        self.current_entries.clear()

    def on_entry(self, entry: AnyEntry) -> None:
        if not isinstance(entry, HumanInput):
            self.current_entries.append(entry)
            return
        matched_inbox = self._match_pending_inbox(entry.text)
        if (
            self.state.active_inbox_id is not None
            and not self.state.active_turn_started
            and not self.current_turn_emitted
            and not self.current_entries
            and (matched_inbox is None or matched_inbox == self.state.active_inbox_id)
        ):
            self._mark_consumed(self.state.active_inbox_id)
            self.state = replace(
                self.state,
                turn_used_display_tool=False,
                active_turn_started=True,
            )
            return
        self.flush(ending_turn=True, end_at=_utc_iso(entry.at))
        self.current_turn_emitted = False
        if matched_inbox is not None:
            self._mark_consumed(matched_inbox)
            self.state = replace(
                self.state,
                active_inbox_id=matched_inbox,
                active_turn_key=f"inbox:{matched_inbox}",
                turn_used_display_tool=False,
                active_turn_started=True,
            )
            return
        next_counter = self.state.turn_counter + 1
        self.state = replace(
            self.state,
            turn_counter=next_counter,
            active_inbox_id=None,
            active_turn_key=f"conv:{self.session_id}:turn:{next_counter}",
            turn_used_display_tool=False,
            active_turn_started=True,
        )


def _read_complete_bytes(
    path: Path, offset: int, prev_inode: int | None
) -> tuple[int, int, bool, bytes]:
    try:
        st = path.stat()
    except OSError:
        return offset, prev_inode or 0, False, b""
    reset = (prev_inode is not None and st.st_ino != prev_inode) or st.st_size < offset
    start = 0 if reset else offset
    if st.st_size <= start:
        return start, st.st_ino, reset, b""
    to_read = min(st.st_size - start, _MAX_READ_BYTES)
    with path.open("rb") as handle:
        _ = handle.seek(start)
        raw = handle.read(to_read)
    last_nl = raw.rfind(b"\n")
    if last_nl < 0:
        return start, st.st_ino, reset, b""
    return start, st.st_ino, reset, raw[: last_nl + 1]


def read_eof_cursor(path: Path) -> tuple[int, int] | None:
    offset = 0
    inode: int | None = None
    while True:
        start, seen_inode, _, complete = _read_complete_bytes(path, offset, inode)
        if not seen_inode:
            return None
        inode = seen_inode
        if not complete:
            return start, inode
        offset = start + len(complete)


@dataclass(slots=True)
class TranscriptProjector:
    adapter: AttachedRuntimeAdapter
    transcript_path: Path
    session_id: str
    auto_display_final: bool = True
    _parser_cursor: object = field(default=None, init=False)
    _open_calls: dict[str, tuple[str, int | None, ProjectedWorkStep]] = field(
        default_factory=dict[str, tuple[str, int | None, ProjectedWorkStep]], init=False
    )

    def has_open_calls(self) -> bool:
        return bool(self._open_calls)

    def settle_open_calls(self, *, ended_at: str | None = None) -> tuple[ProjectionBatch, ...]:
        if not self._open_calls:
            return ()
        grouped: dict[tuple[str, int | None], list[ProjectedWorkStep]] = {}
        while self._open_calls:
            _, (turn_key, inbox_id, open_step) = self._open_calls.popitem()
            settled = replace(
                open_step,
                activity_pending=False,
                ended_at=open_step.ended_at or ended_at,
            )
            grouped.setdefault((turn_key, inbox_id), []).append(settled)
        return tuple(
            ProjectionBatch(turn_key=turn_key, inbox_id=inbox_id, steps=tuple(steps))
            for (turn_key, inbox_id), steps in grouped.items()
        )

    def poll(
        self,
        state: BridgeState,
        *,
        pending_inbox_prompts: Mapping[int, str] | None = None,
    ) -> ProjectionResult:
        start, inode, reset, complete = _read_complete_bytes(
            self.transcript_path, state.transcript_offset, state.transcript_inode
        )
        if reset:
            self._parser_cursor = None
            self._open_calls.clear()
        if not complete:
            next_state = (
                replace(
                    state,
                    transcript_offset=start,
                    transcript_inode=inode or state.transcript_inode,
                )
                if start != state.transcript_offset or (inode and inode != state.transcript_inode)
                else state
            )
            return ProjectionResult(next_state=next_state, batches=(), replies=())

        rows = rows_after(Position(start=0, offset=start, lines=0, sha256=""), complete)
        self._parser_cursor, parsed_entries = self.adapter.parse_transcript_rows(
            rows, self._parser_cursor
        )
        acc = _TurnAccumulator(
            provider=self.adapter.provider,
            session_id=self.session_id,
            auto_display_final=self.auto_display_final,
            state=replace(state, transcript_inode=inode),
            pending_inbox_prompts=pending_inbox_prompts or {},
            batches=[],
            replies=[],
            current_entries=[],
            open_calls=self._open_calls,
        )
        for entry in parsed_entries:
            acc.on_entry(entry)
        acc.flush()
        final_state = replace(
            acc.state, transcript_offset=start + len(complete), transcript_inode=inode
        )
        return ProjectionResult(
            next_state=final_state,
            batches=tuple(acc.batches),
            replies=tuple(acc.replies),
            consumed_inbox_ids=tuple(acc.consumed_inbox_ids),
        )
