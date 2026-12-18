from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from itertools import combinations

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.acp import (
    PlannerRowCodec,
    content_text,
)
from base.lm.harness.antigravity.acp import (
    PromptUsage as PromptUsage,
)
from base.lm.harness.antigravity.mapping import (
    BackgroundNotice,
    OutputProjection,
    PlannerRow,
    corroborates_assistant_chunks,
    has_planner_tokens,
    planner_rows,
    planner_step_usage,
    planner_tokens,
    text_update,
)
from base.lm.harness.antigravity.transcript.input_store import (
    received_keys,
    row_input_key,
)
from base.lm.harness.antigravity.transcript.snapshot import (
    TranscriptSnapshot,
    make_record_projection,
    projected_block_key,
)
from base.lm.harness.antigravity.transport import AgyTransport, prompt_quota_error
from base.lm.harness.base_session import ActiveTurn
from base.lm.harness.delivery import DeliveryLedger, InputPhase
from base.lm.harness.engine import ForegroundStallProof
from base.lm.harness.events import (
    AssistantText,
    BridgeEvent,
    HarnessQuotaExhaustedError,
    ProviderRecordProjection,
    ReasoningDelta,
    ReasoningText,
    TextDelta,
    TurnCompleted,
    Usage,
)
from base.log import logger

_STOP_REASONS = frozenset({"end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"})


type OpenPrompt = tuple[AgyTransport | None, PromptTurn | None]
type OpenPromptReader = Callable[[], OpenPrompt]


def unwritten(ledger: DeliveryLedger, key: str) -> bool:
    return ledger.scope_of(key) is None and ledger.phase(key) in (
        InputPhase.SENT,
        InputPhase.REJECTED,
    )


def _probe_target(
    current: OpenPromptReader, turn_ids: Collection[str]
) -> tuple[AgyTransport, PromptTurn] | None:
    transport, turn = current()
    if transport is None or turn is None or not turn.open_for_wait_probe:
        return None
    return (transport, turn) if set(turn_ids) == {turn.ticket.turn_id} else None


def _probe_current(current: OpenPromptReader, transport: AgyTransport, turn: PromptTurn) -> bool:
    current_transport, current_turn = current()
    return current_transport is transport and current_turn is turn and turn.open_for_wait_probe


async def observe_foreground_stall(
    current: OpenPromptReader,
    turn_ids: Collection[str],
    generation: int,
    accepted_input_watermark: int | None,
) -> ForegroundStallProof | None:
    if (target := _probe_target(current, turn_ids)) is None:
        return None
    transport, turn = target
    watermark = turn.accepted_input_watermark
    if accepted_input_watermark is not None and accepted_input_watermark != watermark:
        return None
    sample = await transport.foreground_idle_sample()
    if sample is None or turn.accepted_input_watermark != watermark:
        return None
    session_id = transport.conversation_id
    if session_id is None or not _probe_current(current, transport, turn):
        return None
    return ForegroundStallProof(
        session_id, generation, turn.ticket.turn_id, watermark, sample.observed, sample.expires
    )


async def confirm_background_wait(
    current: OpenPromptReader,
    turn_ids: Collection[str],
    scheduled_until: Callable[[str], float | None],
) -> bool:
    if (target := _probe_target(current, turn_ids)) is None:
        return False
    transport, turn = target
    return await transport.background_wait(
        partial(scheduled_until, turn.ticket.turn_id)
    ) and _probe_current(current, transport, turn)


def planner_usage(
    rows: Sequence[dict[str, object]], keys: Sequence[str], final_text: str
) -> tuple[Usage, ...]:
    if received_keys(rows, keys) != set(keys):
        return ()
    planner = [
        step.row
        for step in planner_rows(rows, keys)
        if step.input_key is not None and step.notice is None
    ]
    if not planner or not final_text:
        return ()
    last_text = planner[-1].get("content")
    if not isinstance(last_text, str) or last_text.strip() != final_text.strip():
        return ()
    return planner_step_usage(planner)


@dataclass(frozen=True, slots=True)
class TurnBilling:
    usage: Usage
    uncertain: bool = False
    steps: tuple[Usage, ...] = ()
    calls: int = 1


def turn_usage(
    reports: Sequence[PromptUsage],
    steps: Sequence[Usage],
    *,
    request_count: int,
    terminal_reported: bool,
    span_verified: bool = False,
) -> TurnBilling:
    if request_count == 1 and reports:
        return TurnBilling(reports[-1].billed())
    recorded = sum(steps, Usage())
    all_reported = len(reports) == request_count
    if steps and terminal_reported:
        if (all_reported or span_verified) and PromptUsage.covers_cumulative(
            reports, steps, recorded
        ):
            return TurnBilling(reports[-1].billed())
        if all_reported and PromptUsage.covers_disjoint(reports, steps):
            return TurnBilling(sum((report.billed() for report in reports), Usage()))
    if terminal_reported or not steps:
        return TurnBilling(reports[-1].billed() if reports else Usage(), uncertain=True)
    return TurnBilling(recorded + PromptUsage.matched_extras(reports, steps), uncertain=True)


def bill_prompt(
    rows: Sequence[dict[str, object]],
    keys: Sequence[str],
    final_text: str,
    reports: Mapping[int, PromptUsage],
    latest: int,
    *,
    verified: tuple[Usage, ...] | None = None,
) -> TurnBilling:
    steps = planner_usage(rows, keys, final_text) if verified is None else verified
    if verified and len(keys) == 1 and not reports:
        return TurnBilling(sum(verified, Usage()), calls=len(verified), steps=verified)
    bill = turn_usage(
        [reports[request] for request in sorted(reports)],
        steps,
        request_count=len(keys),
        terminal_reported=latest in reports,
        span_verified=verified is not None,
    )
    if bill.uncertain:
        return bill
    return replace(
        bill, calls=max(1, len(steps)), steps=steps if sum(steps, Usage()) == bill.usage else ()
    )


MAX_AMBIGUOUS_PLANNER_ROWS = 10


@dataclass(frozen=True, slots=True)
class _StopText:
    chunks: tuple[dict[str, object], ...] = ()
    seen: frozenset[int] = frozenset()

    def corroborates(self, span: Sequence[PlannerRow], scope: Sequence[PlannerRow]) -> bool:
        terminal = span[-1]
        if not self.chunks or not terminal.final or terminal.index in self.seen:
            return False
        selected = {step.index for step in span}
        foreground = tuple(
            text for step, text in _planner_text(span) if step.index not in self.seen
        )
        detached = (
            tuple(
                text
                for step, text in _planner_text(scope)
                if step.index not in selected and step.index not in self.seen
            )
            if sum(step.terminal for step in scope) > 1
            else ()
        )
        return corroborates_assistant_chunks(self.chunks, foreground, detached)


def _witnesses(
    known: tuple[PlannerRow, ...],
    possible: tuple[PlannerRow, ...],
    reports: Sequence[PromptUsage],
    keys: Sequence[str],
) -> Iterator[tuple[PlannerRow, ...]]:
    if not reports or not all(has_planner_tokens(step.row) for step in (*known, *possible)):
        return
    sole_carried_terminal = _has_sole_carried_terminal(known, possible)
    terminals = {step.index for step in possible if step.final}
    for extra in _receipt_candidates(possible, sole_carried_terminal=sole_carried_terminal):
        span = tuple(sorted((*known, *extra), key=lambda step: step.index))
        if not _matches_reports(span, reports, keys):
            continue
        if (
            sole_carried_terminal
            or not extra
            or terminals.difference(step.index for step in extra)
            or _matches_carried_receipts(span, extra, reports, keys)
        ):
            yield span


def _receipt_candidates(
    possible: tuple[PlannerRow, ...], *, sole_carried_terminal: bool
) -> Iterator[tuple[PlannerRow, ...]]:
    if len(possible) > MAX_AMBIGUOUS_PLANNER_ROWS:
        if sole_carried_terminal:
            yield possible
        return
    for count in range(len(possible) + 1):
        yield from combinations(possible, count)


def _matches_carried_receipts(
    span: Sequence[PlannerRow],
    extra: Sequence[PlannerRow],
    reports: Sequence[PromptUsage],
    keys: Sequence[str],
) -> bool:
    if (
        len(keys) <= 1
        or len(reports) != len(keys)
        or not all(step.carries_notice for step in extra)
    ):
        return False
    for key, report in zip(keys, reports, strict=True):
        steps = tuple(step for step in span if step.input_key == key)
        if not steps or not steps[-1].terminal:
            return False
        if sum((planner_tokens(step.row) for step in steps), Usage()) != report.visible():
            return False
    return True


def _has_sole_carried_terminal(
    known: tuple[PlannerRow, ...],
    possible: tuple[PlannerRow, ...],
) -> bool:
    return (
        bool(possible)
        and all(step.carries_notice for step in possible)
        and sum(step.terminal for step in (*known, *possible)) == 1
    )


def _matches_reports(
    span: Sequence[PlannerRow], reports: Sequence[PromptUsage], keys: Sequence[str]
) -> bool:
    if not span or not span[-1].terminal or span[-1].input_key != keys[-1]:
        return False
    steps = tuple(planner_tokens(step.row) for step in span)
    cumulative = PromptUsage.covers_cumulative(reports, steps, sum(steps, Usage()))
    if len(reports) == len(keys):
        return cumulative or PromptUsage.covers_disjoint(reports, steps)
    return cumulative and set(keys).issubset(step.input_key for step in span)


def _planner_text(steps: Iterable[PlannerRow]) -> Iterator[tuple[PlannerRow, str]]:
    for step in steps:
        value = step.row.get("content")
        if isinstance(value, str) and (text := value.strip()):
            yield step, text


@dataclass(slots=True)
class PromptTurn:
    ticket: ActiveTurn
    transcript_offset: int
    parent_signature: tuple[int, ...] | None = None
    parent_rows_seen: int = 0
    unfinished_parent_notices: set[int] = field(default_factory=set)
    pending_parent_notices: dict[int, BackgroundNotice] = field(default_factory=dict)
    announced_spawns: set[str] = field(default_factory=set[str])
    announced_commands: set[str] = field(default_factory=set[str])
    completed_commands: set[str] = field(default_factory=set[str])
    stop_reason: str | None = None
    stop_deadline: float = 0.0
    keys: list[str] = field(default_factory=list[str])
    requests: dict[int, str] = field(default_factory=dict[int, str])
    prior_timers: dict[str, frozenset[str]] = field(default_factory=dict)
    latest: int = 0
    accepted_input_watermark: int = 0
    reports: dict[int, PromptUsage] = field(default_factory=dict[int, PromptUsage])
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    interrupted: bool = False
    text: list[str] = field(default_factory=list[str])
    verified_steps: tuple[Usage, ...] | None = None
    _verified_rows: tuple[PlannerRow, ...] = ()
    _verified_base: int = 0
    _verified_text: tuple[str, ...] = ()
    _verified_usage_partial: bool = False
    _projection_degraded: bool = False
    _restored_text: bool = False
    _unseen_unkeyed: list[str] = field(default_factory=list[str])
    _stop_text: _StopText = _StopText()
    requires_output_attribution: bool = True
    capture_record_projection: bool = False

    @property
    def open_for_wait_probe(self) -> bool:
        return self.stop_reason is None and not self.ticket.interrupt_requested

    def project_output(
        self,
        update: dict[str, object],
        update_tool: Callable[[dict[str, object], str | None], None],
        *,
        finished: bool = False,
        block: str | None = None,
        foreground_record: bool = False,
    ) -> Iterator[BridgeEvent]:
        if update.get("sessionUpdate") in ("tool_call", "tool_call_update"):
            update_tool(update, block)
        else:
            yield from self.project_text(
                update, finished=finished, block=block, foreground_record=foreground_record
            )

    def project_text(
        self,
        update: dict[str, object],
        *,
        finished: bool,
        block: str | None,
        foreground_record: bool = False,
    ) -> Iterator[BridgeEvent]:
        kind = update.get("sessionUpdate")
        text = content_text(update.get("content"))
        if not text:
            return
        if kind == "agent_message_chunk":
            yield from self.flush_thoughts()
            if block is not None and self.text:
                yield from self.flush_text()
            self.text.append(text)
            yield TextDelta(
                self.ticket.turn_id,
                text,
                block,
                reply_evidence="agy_foreground_record" if foreground_record else None,
            )
            if finished:
                yield from self.flush_text(block=block)
        elif kind == "agent_thought_chunk":
            if self.text:
                yield from self.flush_text()
            if block is not None and self.ticket.thoughts:
                yield from self.flush_thoughts()
            self.ticket.thoughts.append(text)
            yield ReasoningDelta(self.ticket.turn_id, text, block)
            if block is not None:
                yield from self.flush_thoughts(block=block)

    def projected_frames(
        self, projection: OutputProjection, transcript: TranscriptSnapshot
    ) -> Iterator[tuple[dict[str, object], bool, str | None, bool, str | None]]:
        rows = transcript.rows
        offsets = transcript.offsets[projection.offset :]
        if self.capture_record_projection:
            transcript.persist_bindings()
        self.prove_projection(projection, rows)
        for item in projection.project(rows):
            if item.input_key in self.keys:
                block = projected_block_key(offsets, item.evidence)
                foreground_record = (
                    self.requires_output_attribution and block is not None and item.direct_reply
                )
                record_input_key = item.record_input_key if self.capture_record_projection else None
                yield item.frame, item.text_finished, block, foreground_record, record_input_key

    def needs_output_proof(self, projection: OutputProjection, reason: str) -> bool:
        return self.requires_output_attribution or (
            reason != "cancelled"
            and any(
                frame.get("sessionUpdate") == "agent_message_chunk" for frame in projection.pending
            )
        )

    def unbound_frames(
        self, projection: OutputProjection, *, include_text: bool = False
    ) -> Iterator[dict[str, object]]:
        if self.requires_output_attribution:
            return
        frames = tuple(projection.pending)
        projection.pending.clear()
        for frame in frames:
            if (include_text and not self._restored_text) or frame.get("sessionUpdate") in (
                "tool_call",
                "tool_call_update",
            ):
                yield frame
            else:
                projection.pending.append(frame)

    def quota_fault(
        self, error: object, transcript: TranscriptSnapshot, now: datetime
    ) -> HarnessQuotaExhaustedError | None:
        fault = prompt_quota_error(error, now)
        if fault is not None:
            return fault
        rows = transcript.rows[self.transcript_offset :]
        if not rows or rows[-1].get("type") != "ERROR_MESSAGE":
            return None
        boundary = next(
            (
                row
                for row in reversed(rows[:-1])
                if row.get("type") in {"USER_INPUT", "SYSTEM_MESSAGE"}
            ),
            None,
        )
        if boundary is None or row_input_key(boundary, self.keys) is None:
            return None
        return prompt_quota_error({"message": rows[-1].get("error")}, now)

    def prompt_stop(self, request: int, response: dict[str, object]) -> tuple[str | None, object]:
        result = response.get("result")
        if not is_object_dict(result):
            return None, response.get("error")
        reason = result.get("stopReason")
        if not isinstance(reason, str) or reason not in _STOP_REASONS:
            return None, response.get("error", reason)
        if (usage := PromptUsage.from_result(result.get("usage"))) is not None:
            self.reports[request] = usage
        return reason, None

    def flush_text(
        self, *, block: str | None = None, record_unseen: bool = True
    ) -> Iterator[ReasoningText | AssistantText]:
        yield from self.flush_thoughts()
        text = "".join(self.text).strip()
        self.text.clear()
        if text:
            self.ticket.parts.append(text)
            if block is None and record_unseen:
                self._unseen_unkeyed.append(text)
            yield AssistantText(self.ticket.turn_id, text, block=block)

    def flush_thoughts(self, *, block: str | None = None) -> Iterator[ReasoningText]:
        text = "".join(self.ticket.thoughts).strip()
        self.ticket.thoughts.clear()
        if text:
            yield ReasoningText(self.ticket.turn_id, text, block)

    def register_request(
        self, request: int, key: str, *, accepted_input_watermark: int = 0
    ) -> None:
        self.accepted_input_watermark = max(self.accepted_input_watermark, accepted_input_watermark)
        self.keys.append(key)
        self.requests[request] = key
        self.latest = request
        self.stop_reason = None
        self.verified_steps = None
        self._verified_text = ()
        self._verified_usage_partial = False
        self._projection_degraded = False
        self._restored_text = False
        self._stop_text = _StopText()

    def record_stop(self, reason: str, projection: OutputProjection) -> None:
        self.stop_reason = reason
        self._stop_text = _StopText(
            chunks=tuple(
                frame
                for frame in projection.pending
                if frame.get("sessionUpdate") == "agent_message_chunk"
            ),
            seen=frozenset(index for index, field, _ in projection.seen if field == "content"),
        )

    def prove_projection(
        self, projection: OutputProjection, rows: Sequence[dict[str, object]]
    ) -> None:
        if self.stop_reason is None or self.verified_steps is not None:
            return
        scope = tuple(step for step in projection.steps(rows) if step.input_key in self.keys)
        known = tuple(step for step in scope if projection.owns(step))
        possible = tuple(step for step in scope if not projection.owns(step))
        proof = self._confirmed_projection(known, possible, projection)
        if proof is None:
            return
        span, excluded = proof
        self._apply_projection(projection, span, excluded, scope_size=len(scope))

    def _apply_projection(
        self,
        projection: OutputProjection,
        span: tuple[PlannerRow, ...],
        excluded: tuple[PlannerRow, ...],
        *,
        scope_size: int,
    ) -> None:
        projection.confirm_span(span, excluded)
        self._verified_rows = span
        self._verified_base = projection.offset
        self.verified_steps = tuple(planner_tokens(step.row) for step in span)
        self._verified_text = tuple(text for _, text in _planner_text(span))
        self._verified_usage_partial = len(span) + len(excluded) < scope_size or not all(
            has_planner_tokens(step.row) for step in span
        )

    def _confirmed_projection(
        self,
        known: tuple[PlannerRow, ...],
        possible: tuple[PlannerRow, ...],
        projection: OutputProjection,
    ) -> tuple[tuple[PlannerRow, ...], tuple[PlannerRow, ...]] | None:
        if self.stop_reason == "cancelled":
            return known, ()
        reports = self._projection_reports()
        if (
            known
            and self._proves_end(known[-1])
            and (not reports or (projection.fences_replay and not possible))
        ):
            return known, tuple(step for step in possible if step.index > known[-1].index)
        span = self._receipt_span(known, possible, reports)
        if span is None:
            return None
        chosen = {step.index for step in span}
        return span, tuple(step for step in possible if step.index not in chosen)

    def _receipt_span(
        self,
        known: tuple[PlannerRow, ...],
        possible: tuple[PlannerRow, ...],
        reports: Sequence[PromptUsage],
    ) -> tuple[PlannerRow, ...] | None:
        witnesses = _witnesses(known, possible, reports, self.keys)
        span = next(witnesses, None)
        if span is None or next(witnesses, None) is not None:
            return None
        scope = tuple(sorted((*known, *possible), key=lambda step: step.index))
        if (
            span[-1].carries_notice
            and span[-1] not in known
            and not self._stop_text.corroborates(span, scope)
        ):
            return None
        return span

    def _proves_end(self, step: PlannerRow) -> bool:
        report = self.reports.get(self.latest)
        return step.input_key == self.keys[-1] and (
            step.terminal
            or (
                self.stop_reason == "end_turn"
                and step.blank_reply
                and report is not None
                and report.output == 0
            )
        )

    def _projection_reports(self) -> tuple[PromptUsage, ...]:
        if self.latest not in self.reports:
            return ()
        return tuple(self.reports[request] for request in sorted(self.reports))

    def projection_ready(
        self, projection: OutputProjection, rows: Sequence[dict[str, object]]
    ) -> bool:
        if self.verified_steps is not None:
            return True
        if self.stop_reason != "cancelled" and not self._latest_marker_recorded(rows):
            return False
        return self._projection_frames_ready(projection, rows)

    def _projection_frames_ready(
        self, projection: OutputProjection, rows: Sequence[dict[str, object]]
    ) -> bool:
        scope = [step for step in projection.steps(rows) if step.input_key in self.keys]
        if any(not projection.owns(step) for step in scope):
            return False
        if scope and scope[-1].final:
            return (len(self.reports) < len(self.keys) or self.latest not in self.reports) and (
                scope[-1].index,
                "content",
                0,
            ) in projection.seen
        return not projection.pending and (
            bool(scope) or not any(report.output for report in self._projection_reports())
        )

    def _latest_marker_recorded(self, rows: Sequence[dict[str, object]]) -> bool:
        return self.keys[-1] in received_keys(rows[self.transcript_offset :], self.keys)

    def settle_projection(
        self,
        projection: OutputProjection,
        rows: Sequence[dict[str, object]],
        monotonic: Callable[[], float],
        *,
        at_poll: bool = False,
    ) -> str | None:
        reason = self.stop_reason
        if reason is None or self.projection_ready(projection, rows):
            return reason
        if self.requires_output_attribution:
            if monotonic() < self.stop_deadline:
                return None
        elif not at_poll:
            return None
        scope = tuple(step for step in projection.steps(rows) if step.input_key in self.keys)
        owned = tuple(step for step in scope if projection.owns(step))
        if owned:
            self._apply_projection(projection, owned, (), scope_size=len(scope))
        self._projection_degraded = True
        logger.warning(
            "Settling completed agy ACP prompt with only attributed output",
            event="agy_acp_attribution_degraded",
            turn_id=self.ticket.turn_id,
            unresolved_rows=len(scope) - len(owned),
            pending_frames=len(projection.pending),
        )
        return reason

    def close_projection(
        self, projection: OutputProjection, rows: Sequence[dict[str, object]]
    ) -> None:
        accounted = self.verified_steps is not None and not self._projection_degraded
        if accounted and not self._restored_text and projection.has_undrained_native:
            projection.retain_native_prefix(rows)
        else:
            projection.pending.clear()
        projection.close_foreground(
            self.keys,
            len(rows),
            accounted=accounted,
            cancelled=self.interrupted,
            degraded=self._projection_degraded,
        )

    def _finish_streamed(self, remainder: str, *, record_only: bool) -> Iterator[BridgeEvent]:
        if remainder:
            self.text.append(remainder)
            yield TextDelta(self.ticket.turn_id, remainder, None)
        for event in self.flush_text(record_unseen=False):
            yield (
                replace(event, record_only=True)
                if record_only and isinstance(event, AssistantText)
                else event
            )

    def _reconcile_unkeyed(
        self,
        projection: OutputProjection,
        rows: Sequence[dict[str, object]],
        *,
        confirmed_only: bool,
    ) -> list[tuple[tuple[int, str, int], str]]:
        candidates = [
            ((step.index, "content", 0), text)
            for step, text in _planner_text(projection.steps(rows))
            if step.input_key in self.keys
            and (step.index in projection.confirmed if confirmed_only else projection.owns(step))
            and (step.index, "content", 0) not in projection.seen
        ]
        if self._unseen_unkeyed:
            PlannerRowCodec.reconcile_unseen_unkeyed(
                self._unseen_unkeyed, candidates, projection.seen
            )
        return [(ev, text) for ev, text in candidates if ev not in projection.seen]

    def settle_streamed_text(
        self, projection: OutputProjection, transcript: TranscriptSnapshot
    ) -> Iterator[BridgeEvent]:
        if not self.text:
            return
        candidates = self._reconcile_unkeyed(projection, transcript.rows, confirmed_only=False)
        if self._unseen_unkeyed:
            return
        streamed = "".join(self.text)
        for evidence, text in candidates:
            rem = PlannerRowCodec.streamed_remainder(streamed, text)
            if rem is not None and PlannerRowCodec.consume_pending_text(projection.pending, rem):
                projection.seen.add(evidence)
                yield from self._finish_streamed(rem, record_only=False)
                return

    def restore_verified_text(
        self, projection: OutputProjection, transcript: TranscriptSnapshot
    ) -> Iterator[BridgeEvent]:
        if self.verified_steps is None:
            return
        for evidence, text in self._reconcile_unkeyed(
            projection, transcript.rows, confirmed_only=True
        ):
            self._restored_text = True
            projection.seen.add(evidence)
            if (
                self.text
                and (rem := PlannerRowCodec.streamed_remainder("".join(self.text), text))
                is not None
            ):
                yield from self._finish_streamed(rem, record_only=True)
                continue
            block = projected_block_key(transcript.offsets[projection.offset :], evidence)
            for event in self.project_text(text_update(text), finished=True, block=block):
                yield (
                    replace(event, record_only=True) if isinstance(event, AssistantText) else event
                )

    def complete(
        self,
        transcript: TranscriptSnapshot,
        reason: str,
        session_id: str | None,
        monotonic_now: float,
        generation: int,
    ) -> TurnCompleted:
        ticket = self.ticket
        parts = self._verified_text or ticket.parts
        final = parts[-1] if parts else ""
        bill = bill_prompt(
            transcript.rows[self.transcript_offset :],
            self.keys,
            final,
            self.reports,
            self.latest,
            verified=self.verified_steps,
        )
        interrupted = reason == "cancelled"
        subtype = "interrupted" if interrupted else "denied" if ticket.denials else "success"
        return TurnCompleted(
            turn_id=ticket.turn_id,
            session_id=session_id,
            text="\n".join(parts),
            subtype=subtype,
            is_error=reason != "end_turn" or bool(ticket.denials),
            interrupted=interrupted,
            stop_reason=reason,
            num_turns=bill.calls,
            duration_ms=int((monotonic_now - (ticket.started_at or 0)) * 1000),
            usage=bill.usage,
            usage_uncertain=bill.uncertain
            or self._projection_degraded
            or (self._verified_usage_partial and self.latest not in self.reports),
            cost_usd=None,
            cumulative_cost_usd=None,
            permission_denials=tuple(ticket.denials),
            steps=bill.steps,
            generation=generation,
            record_projection=self._record_projection(transcript),
        )

    def _record_projection(self, transcript: TranscriptSnapshot) -> ProviderRecordProjection | None:
        span = self._verified_rows
        if (
            not self.capture_record_projection
            or self._projection_degraded
            or not span
            or self.stop_reason == "cancelled"
            or transcript.file_id is None
        ):
            return None
        rows = tuple((step.input_key, step.input_index, step.index) for step in span)
        return make_record_projection(transcript, self.keys, self._verified_base, rows)
