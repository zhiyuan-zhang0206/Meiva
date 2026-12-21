"""Hold Antigravity USER_INPUT drafts until LLM context-window entry evidence arrives."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field

from base.lm.harness.antigravity.transcript.window import (
    desktop_input_id,
    system_message_subagent,
)
from base.lm.harness.session.transcript.drafts import DraftKind, Projection, TimelineDraft
from base.lm.harness.session.transcript.record_file import Block, FileRow

_PLANNER_STARTED_STATUSES = frozenset({"DONE", "GENERATING", "RUNNING"})


def _valid_step_index(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _is_input_release_row(row: FileRow) -> bool:
    row_type, row_status = row.row.get("type"), row.row.get("status")
    if row_type == "PLANNER_RESPONSE" and row_status in _PLANNER_STARTED_STATUSES:
        return True
    return row_type == "ERROR_MESSAGE" and row_status == "DONE"


@dataclass(frozen=True, slots=True)
class ReadyDraft:
    draft: TimelineDraft
    subagent_sender: str | None = None
    source_row: FileRow | None = None
    desktop_key: str | None = None


@dataclass(frozen=True, slots=True)
class _HeldUserInput:
    step_index: int | None
    draft: TimelineDraft
    source_row: FileRow
    desktop_key: str | None


@dataclass(slots=True)
class InputHoldBuffer:
    """Buffer USER_INPUT drafts until a PLANNER_RESPONSE or ERROR_MESSAGE releases them."""

    _held: list[_HeldUserInput] = field(default_factory=list, init=False)

    def clear(self) -> None:
        self._held.clear()

    def _drain(self, count: int | None = None) -> list[ReadyDraft]:
        if count is None:
            batch = self._held
            self._held = []
        else:
            batch = self._held[:count]
            del self._held[:count]
        return [
            ReadyDraft(
                draft=held.draft,
                source_row=held.source_row,
                desktop_key=held.desktop_key,
            )
            for held in batch
        ]

    def drain_live_planner(self, live_planner_step: int | None) -> list[ReadyDraft]:
        if live_planner_step is None or not self._held:
            return []
        ready = 0
        for held in self._held:
            if held.step_index is None or live_planner_step <= held.step_index:
                break
            ready += 1
        return self._drain(ready) if ready else []

    def _consume_user_input(
        self, row: FileRow, row_drafts: Sequence[TimelineDraft], *, emit: bool
    ) -> list[ReadyDraft]:
        step_index = _valid_step_index(row.row.get("step_index"))
        desktop_key = desktop_input_id(row)
        non_user: list[ReadyDraft] = []
        for draft in row_drafts:
            if draft.kind is DraftKind.USER_MESSAGE:
                self._held.append(_HeldUserInput(step_index, draft, row, desktop_key))
            elif emit:
                non_user.append(ReadyDraft(draft=draft, source_row=row))
        return non_user

    def consume_block(
        self, block: Block, projection: Projection, *, emit: bool
    ) -> list[ReadyDraft]:
        drafts_by_row: dict[int, list[TimelineDraft]] = defaultdict(list)
        row_offsets = {row.offset for row in block.rows}
        for draft in projection.drafts:
            drafts_by_row[draft.order.seq].append(draft)
        out: list[ReadyDraft] = []
        for row in block.rows:
            row_drafts = drafts_by_row.get(row.offset, ())
            if row.row.get("type") == "USER_INPUT" and row.row.get("status") == "DONE":
                out.extend(self._consume_user_input(row, row_drafts, emit=emit))
                continue
            if _is_input_release_row(row):
                if emit:
                    out.extend(self._drain())
                else:
                    self._held.clear()
            if emit:
                sender = system_message_subagent(row)
                out.extend(
                    ReadyDraft(draft=draft, subagent_sender=sender, source_row=row)
                    for draft in row_drafts
                )
        if emit:
            out.extend(
                ReadyDraft(draft=draft)
                for draft in projection.drafts
                if draft.order.seq not in row_offsets
            )
        return out
