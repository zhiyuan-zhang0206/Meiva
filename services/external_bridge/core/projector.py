from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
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
    HumanInput,
    ToolCall,
)

from .bridge_state import BridgeState

_MAX_READ_BYTES: Final[int] = 16 * 1024 * 1024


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
        for inbox_id, prompt_text in self.pending_inbox_prompts.items():
            if prompt_text.strip() and prompt_text.strip() in normalized:
                return inbox_id
        return None

    def flush(self) -> None:
        if not self.current_entries:
            return
        turn_key = self._ensure_turn_key()
        steps = tuple(entries_to_work_steps(self.current_entries))
        if steps:
            self.batches.append(
                ProjectionBatch(
                    turn_key=turn_key,
                    inbox_id=self.state.active_inbox_id,
                    steps=steps,
                )
            )
            self.current_turn_emitted = True
        tool_call_seqs: set[int] = set()
        for entry in self.current_entries:
            if isinstance(entry, ToolCall):
                tool_call_seqs.add(entry.order.seq)
                if is_user_display_tool(entry.name):
                    self.state = replace(self.state, turn_used_display_tool=True)
        if self.auto_display_final and not self.state.turn_used_display_tool:
            for entry in self.current_entries:
                if (
                    isinstance(entry, AgentText)
                    and entry.complete
                    and entry.order.seq not in tool_call_seqs
                    and entry.text.strip()
                ):
                    op_key = f"bridge:{self.provider}:{self.session_id}:{entry.key}"
                    if op_key not in self.state.displayed_operation_keys:
                        self.replies.append(
                            ProjectedFinalReply(
                                turn_key=turn_key,
                                inbox_id=self.state.active_inbox_id,
                                content=entry.text.strip(),
                                operation_key=op_key,
                            )
                        )
                        self.state = self.state.with_displayed_reply(op_key)
        self.current_entries.clear()

    def on_entry(self, entry: AnyEntry) -> None:
        if not isinstance(entry, HumanInput):
            self.current_entries.append(entry)
            return
        matched_inbox = self._match_pending_inbox(entry.text)
        if (
            self.state.active_inbox_id is not None
            and not self.current_turn_emitted
            and not self.current_entries
            and (matched_inbox is None or matched_inbox == self.state.active_inbox_id)
        ):
            self.state = replace(self.state, turn_used_display_tool=False)
            return
        self.flush()
        self.current_turn_emitted = False
        if matched_inbox is not None:
            self.state = replace(
                self.state,
                active_inbox_id=matched_inbox,
                active_turn_key=f"inbox:{matched_inbox}",
                turn_used_display_tool=False,
            )
            return
        next_counter = self.state.turn_counter + 1
        self.state = replace(
            self.state,
            turn_counter=next_counter,
            active_inbox_id=None,
            active_turn_key=f"conv:{self.session_id}:turn:{next_counter}",
            turn_used_display_tool=False,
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
        )
