"""Hold Claude Code user-message drafts until LLM context-window entry evidence arrives."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.claude.peer import peer_message
from base.lm.harness.session.transcript.drafts import DraftKind, Projection, TimelineDraft
from base.lm.harness.session.transcript.record_file import Block, FileRow

_SYNTHETIC_MODEL = "<synthetic>"
_INTERRUPT_PREFIX = "[Request interrupted by user"


def row_wire_id(row: FileRow) -> str | None:
    """Extract the stable Claude wire UUID identifying a user message row."""
    raw = row.row
    peer = peer_message(raw)
    if peer is not None:
        return peer.message_id
    row_type = raw.get("type")
    if row_type == "user":
        uuid = raw.get("uuid")
        return uuid if isinstance(uuid, str) and uuid else None
    if row_type == "attachment":
        attachment = raw.get("attachment")
        if is_object_dict(attachment) and attachment.get("type") == "queued_command":
            source = attachment.get("source_uuid")
            return source if isinstance(source, str) and source else None
    return None


def _is_release_row(row: FileRow, row_drafts: Sequence[TimelineDraft]) -> bool:
    raw = row.row
    row_type = raw.get("type")
    if row_type == "assistant":
        if raw.get("isApiErrorMessage") is True:
            return True
        message = raw.get("message")
        return is_object_dict(message) and message.get("model") != _SYNTHETIC_MODEL
    if row_type == "system" and raw.get("subtype") == "stop_hook_summary":
        return True
    if row_type == "user":
        message = raw.get("message")
        content = message.get("content") if is_object_dict(message) else None
        if isinstance(content, str) and content.startswith(_INTERRUPT_PREFIX):
            return True
    return any(
        draft.kind is DraftKind.SYSTEM_NOTE and draft.source in {"interrupt", "failure", "error"}
        for draft in row_drafts
    )


@dataclass(frozen=True, slots=True)
class ClaudeReadyDraft:
    draft: TimelineDraft
    source_row: FileRow | None = None
    native_key: str | None = None


@dataclass(frozen=True, slots=True)
class _HeldUserInput:
    draft: TimelineDraft
    source_row: FileRow
    wire_id: str | None


@dataclass(slots=True)
class ClaudeInputHoldBuffer:
    """Buffer Claude USER_MESSAGE drafts until assistant/error/interrupt evidence arrives."""

    _held: list[_HeldUserInput] = field(default_factory=list, init=False)

    def clear(self) -> None:
        self._held.clear()

    def _drain(self, match_wire_id: Callable[[str], str | None]) -> list[ClaudeReadyDraft]:
        batch = self._held
        self._held = []
        return [
            ClaudeReadyDraft(
                draft=held.draft,
                source_row=held.source_row,
                native_key=(match_wire_id(held.wire_id) if held.wire_id is not None else None),
            )
            for held in batch
        ]

    def consume_block(
        self,
        block: Block,
        projection: Projection,
        *,
        emit: bool,
        match_wire_id: Callable[[str], str | None],
    ) -> list[ClaudeReadyDraft]:
        drafts_by_row: dict[int, list[TimelineDraft]] = defaultdict(list)
        row_offsets = {row.offset for row in block.rows}
        for draft in projection.drafts:
            drafts_by_row[draft.order.seq].append(draft)
        out: list[ClaudeReadyDraft] = []
        for row in block.rows:
            row_drafts = drafts_by_row.get(row.offset, ())
            if _is_release_row(row, row_drafts):
                if emit:
                    out.extend(self._drain(match_wire_id))
                else:
                    self._held.clear()
            wire_id = row_wire_id(row)
            for draft in row_drafts:
                if draft.kind is DraftKind.USER_MESSAGE:
                    self._held.append(_HeldUserInput(draft, row, wire_id))
                elif emit:
                    out.append(ClaudeReadyDraft(draft=draft, source_row=row))
        if emit:
            out.extend(
                ClaudeReadyDraft(draft=draft)
                for draft in projection.drafts
                if draft.order.seq not in row_offsets
            )
        return out
