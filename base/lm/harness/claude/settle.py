from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from base.api_contracts.harness.arp.events import TurnCompleted
from base.lm.harness.claude.mapping import (
    AssistantError,
    ResultFields,
    parse_result,
    sanitize_error_text,
)
from base.lm.harness.session import SessionTotals
from base.lm.harness.session.failure import CompactCompletion

# meiva:note
# How one result message settles a turn: what the outcome is, what the stream is told, and what
# the session has spent afterwards. Pure, so the two shapes the base session consumes cannot
# disagree about the text, the step count or the running total.
# meiva:link base/lm/harness/claude/docs/claude.md


@dataclass(frozen=True, slots=True)
class RunningTurn:
    turn_id: str
    parts: tuple[str, ...]
    steps: int
    assistant_errors: tuple[AssistantError, ...] = ()


@dataclass(frozen=True, slots=True)
class ResultSettlement:
    totals: SessionTotals
    session_id: str | None
    completed: TurnCompleted


@dataclass(frozen=True, slots=True)
class PendingCompact:
    completion: CompactCompletion = field(default_factory=CompactCompletion)

    def fail(self, message: str) -> None:
        self.completion.fail(message)

    def result(self, message: Mapping[str, object]) -> None:
        fields = parse_result(message)
        if fields.is_error or fields.errors:
            detail = "; ".join(fields.errors) or fields.result_text or fields.subtype
            self.completion.fail(f"Claude compaction failed: {detail}")
            return
        self.completion.mark_confirmed()


def turn_cost(total: float | None, before: float | None) -> float | None:
    """What a turn added to the CLI's running total; None when either end is unknown."""
    if total is None or before is None:
        return None
    return total - before if total >= before else total


# `cost_before` is the running total of the result before this one, None when nobody saw it.
def settle_result(
    fields: ResultFields,
    *,
    turn: RunningTurn,
    session_id: str | None,
    totals: SessionTotals,
    cost_before: float | None,
) -> ResultSettlement:
    text = "\n".join(turn.parts).strip() or (fields.result_text or "")
    resolved_session = fields.session_id or session_id
    cost = turn_cost(fields.total_cost_usd, cost_before)
    updated = totals.with_turn(fields.usage, cost)
    is_error = fields.is_error or (bool(turn.assistant_errors) and not fields.interrupted)
    api_error_status, error_code, errors = _resolve_errors(fields, turn, is_error=is_error)
    completed = TurnCompleted(
        turn_id=turn.turn_id,
        session_id=resolved_session,
        text=text,
        subtype=fields.subtype,
        is_error=is_error,
        interrupted=fields.interrupted,
        stop_reason=fields.stop_reason,
        num_turns=max(fields.num_turns, turn.steps, 1),
        duration_ms=fields.duration_ms,
        usage=fields.usage,
        cost_usd=cost,
        cumulative_cost_usd=fields.total_cost_usd,
        permission_denials=fields.permission_denials,
        api_error_status=api_error_status,
        errors=errors,
        error_code=error_code,
    )
    return ResultSettlement(totals=updated, session_id=resolved_session, completed=completed)


def _resolve_errors(
    fields: ResultFields, turn: RunningTurn, *, is_error: bool
) -> tuple[int | None, str | None, tuple[str, ...]]:
    api_error_status = fields.api_error_status
    if not is_error or not turn.assistant_errors:
        return api_error_status, None, fields.errors
    if api_error_status is None:
        api_error_status = next(
            (e.api_error_status for e in turn.assistant_errors if e.api_error_status is not None),
            None,
        )
    error_code = next((e.error for e in reversed(turn.assistant_errors) if e.error), None)
    errors = fields.errors or _assistant_error_details(turn.assistant_errors, fields.result_text)
    return api_error_status, error_code, errors


def _assistant_error_details(
    assistant_errors: tuple[AssistantError, ...], result_text: str | None
) -> tuple[str, ...]:
    texts = tuple(dict.fromkeys(e.text for e in assistant_errors if e.text))
    if texts:
        return texts
    if result_text and (sanitized := sanitize_error_text(result_text)):
        return (sanitized,)
    return ()
