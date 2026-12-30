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
from base.lm.harness.session.failure import CompactCompletion

# meiva:note
# A live result reports diagnostics and the terminal status. The transcript supplies history.
# meiva:link base/lm/harness/claude/docs/claude.md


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


def settle_result(
    fields: ResultFields,
    *,
    turn_id: str,
    session_id: str | None,
    assistant_errors: tuple[AssistantError, ...],
    cost_before: float | None,
) -> TurnCompleted:
    is_error = fields.is_error or (bool(assistant_errors) and not fields.interrupted)
    api_error_status, error_code, errors = _resolve_errors(
        fields, assistant_errors, is_error=is_error
    )
    return TurnCompleted(
        turn_id=turn_id,
        session_id=fields.session_id or session_id,
        text=fields.result_text or "",
        subtype=fields.subtype,
        is_error=is_error,
        interrupted=fields.interrupted,
        stop_reason=fields.stop_reason,
        num_turns=max(fields.num_turns, 1),
        duration_ms=fields.duration_ms,
        usage=fields.usage,
        cost_usd=turn_cost(fields.total_cost_usd, cost_before),
        cumulative_cost_usd=fields.total_cost_usd,
        permission_denials=fields.permission_denials,
        api_error_status=api_error_status,
        errors=errors,
        error_code=error_code,
    )


def _resolve_errors(
    fields: ResultFields, assistant_errors: tuple[AssistantError, ...], *, is_error: bool
) -> tuple[int | None, str | None, tuple[str, ...]]:
    api_error_status = fields.api_error_status
    if not is_error or not assistant_errors:
        return api_error_status, None, fields.errors
    if api_error_status is None:
        api_error_status = next(
            (e.api_error_status for e in assistant_errors if e.api_error_status is not None),
            None,
        )
    error_code = next((e.error for e in reversed(assistant_errors) if e.error), None)
    errors = fields.errors or _assistant_error_details(assistant_errors, fields.result_text)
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
