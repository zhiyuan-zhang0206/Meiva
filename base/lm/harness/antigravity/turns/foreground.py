from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Literal

from base.api_contracts.harness.arp.events import (
    AssistantText,
    ReasoningDelta,
    ReasoningText,
    TextBlockCompleted,
    TextDelta,
    TurnCompleted,
    Usage,
)
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.transcript.input_store import row_input_key
from base.lm.harness.antigravity.transcript.snapshot import TranscriptSnapshot, is_record_notice
from base.lm.harness.antigravity.wire.acp import PlannerRowCodec, content_text
from base.lm.harness.base_session import ActiveTurn
from base.lm.harness.delivery import DeliveryLedger, InputPhase

_STOP_REASONS = frozenset({"end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"})

type Preview = AssistantText | ReasoningDelta | ReasoningText | TextBlockCompleted | TextDelta


def unwritten(ledger: DeliveryLedger, key: str) -> bool:
    return ledger.scope_of(key) is None and ledger.phase(key) in (
        InputPhase.SENT,
        InputPhase.REJECTED,
    )


def prompt_stop(response: dict[str, object]) -> tuple[str | None, object]:
    result = response.get("result")
    if not is_object_dict(result):
        return None, response.get("error")
    reason = result.get("stopReason")
    if not isinstance(reason, str) or reason not in _STOP_REASONS:
        return None, response.get("error", reason)
    return reason, None


def _finished_planner(row: dict[str, object]) -> bool:
    return row.get("type") == "PLANNER_RESPONSE" and row.get("status") == "DONE"


def _starts_record_segment(row: dict[str, object]) -> bool:
    return row.get("type") == "USER_INPUT" or is_record_notice(row)


@dataclass(slots=True)
class PromptTurn:
    ticket: ActiveTurn
    transcript_offset: int
    keys: list[str] = field(default_factory=list[str])
    requests: dict[int, str] = field(default_factory=dict[int, str])
    latest: int = 0
    stop_pending: bool = False
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    interrupted: bool = False
    _preview_kind: Literal["reply", "reasoning"] | None = None
    _preview_chunks: list[str] = field(default_factory=list[str])
    _preview_number: int = 0

    def register_request(self, request: int, key: str) -> None:
        self.keys.append(key)
        self.requests[request] = key
        self.latest = request
        self.stop_pending = False

    @property
    def _block(self) -> str:
        return f"preview:{self._preview_number}"

    def preview(
        self, update: dict[str, object], kind: Literal["reply", "reasoning"]
    ) -> Iterator[Preview]:
        text = content_text(update.get("content"))
        if not text:
            return
        if self._preview_kind != kind:
            yield from self.close_preview()
            self._preview_kind = kind
        self._preview_chunks.append(text)
        if kind == "reply":
            yield TextDelta(self.ticket.turn_id, text, self._block)
        else:
            yield ReasoningDelta(self.ticket.turn_id, text, self._block)

    def close_preview(self) -> Iterator[Preview]:
        if (kind := self._preview_kind) is None:
            return
        text = "".join(self._preview_chunks).strip()
        turn_id, block = self.ticket.turn_id, self._block
        self._preview_kind = None
        self._preview_chunks.clear()
        self._preview_number += 1
        if text:
            if kind == "reply":
                self.ticket.parts.append(text)
                yield AssistantText(turn_id, text, block=block, already_streamed=True)
            else:
                yield ReasoningText(turn_id, text, block, already_streamed=True)
        yield TextBlockCompleted(turn_id, block, kind)

    def _latest_input(self, transcript: TranscriptSnapshot) -> int | None:
        for index in range(len(transcript.rows) - 1, self.transcript_offset - 1, -1):
            if row_input_key(transcript.rows[index], self.keys) == self.keys[-1]:
                return index
        return None

    def transcript_error(self, transcript: TranscriptSnapshot) -> str | None:
        after = self._latest_input(transcript)
        if after is None:
            return None
        error = None
        for row in transcript.rows[after + 1 :]:
            if _starts_record_segment(row):
                break
            if _finished_planner(row):
                error = None
                if not row.get("tool_calls"):
                    break
            if row.get("type") == "ERROR_MESSAGE":
                error = row.get("error")
        return error if isinstance(error, str) and error.strip() else None

    def unanswered_from(self, transcript: TranscriptSnapshot) -> int | None:
        """Find the first native step missing from the file after the latest input."""
        index = self._latest_input(transcript)
        start = self.transcript_offset if index is None else index + 1
        rows = transcript.rows[start:]
        held: set[int] = set()
        for row in rows:
            if index is not None and _starts_record_segment(row):
                index = None
            if index is not None and _finished_planner(row) and not row.get("tool_calls"):
                return None
            if type(step := row.get("step_index")) is int and (
                row.get("type") != "PLANNER_RESPONSE" or _finished_planner(row)
            ):
                held.add(step)
        preceding = transcript.rows[start - 1] if start > 0 else {}
        last = preceding.get("step_index")
        offset = last + 1 if type(last) is int else 0
        while offset in held:
            offset += 1
        return offset

    def _recorded_calls(self, transcript: TranscriptSnapshot) -> tuple[Usage, ...]:
        # A receipt can include an earlier request or a native wake. Use only planner
        # counters inside a single bound input's uninterrupted record span.
        if len(self.keys) != 1 or (start := self._latest_input(transcript)) is None:
            return ()
        planners: list[dict[str, object]] = []
        for row in transcript.rows[start + 1 :]:
            if _starts_record_segment(row):
                break
            if row.get("type") == "PLANNER_RESPONSE":
                if not _finished_planner(row):
                    return ()
                planners.append(row)
                if not row.get("tool_calls"):
                    return PlannerRowCodec.step_usage(planners)
        return ()

    def complete(
        self,
        transcript: TranscriptSnapshot,
        reason: str,
        session_id: str | None,
        monotonic_now: float,
        generation: int,
    ) -> TurnCompleted:
        ticket = self.ticket
        calls = self._recorded_calls(transcript)
        interrupted = reason == "cancelled"
        return TurnCompleted(
            turn_id=ticket.turn_id,
            session_id=session_id,
            text="\n".join(ticket.parts),
            subtype="interrupted" if interrupted else "denied" if ticket.denials else "success",
            is_error=reason != "end_turn" or bool(ticket.denials),
            interrupted=interrupted,
            stop_reason=reason,
            num_turns=max(1, len(calls)),
            duration_ms=int((monotonic_now - (ticket.started_at or 0)) * 1000),
            usage=sum(calls, Usage()),
            usage_uncertain=not calls,
            cost_usd=None,
            cumulative_cost_usd=None,
            permission_denials=tuple(ticket.denials),
            steps=calls,
            generation=generation,
        )
