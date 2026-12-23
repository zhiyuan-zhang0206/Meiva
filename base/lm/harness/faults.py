# meiva:note
# What a failed harness turn says about itself, decided apart from the bridge that raises it.
#
# A failure has one detail: what the CLI declared as an error. Everything else the CLI reports
# about the turn -- its stop reason, its status -- is a fact about how the turn ended, not a
# statement about what went wrong, so it is named as a fact and never quoted as the reason.
#
# Two incidents decided that split. A Claude result that reports a failed API call carries
# `is_error=True` with `subtype="success"` and the HTTP status in `api_error_status` -- the SDK
# documents that shape; read from the wrong fields, the 400 that ended a claude_code turn on
# once printed `failed (success): stop_sequence`, naming a successful stop reason and a
# successful subtype for a dead turn, while the provider's own sentence was dropped. Then
# an `agy` turn that reported a failure without saying why printed the assistant's own
# reply as the reason, and that drove three readers into three different wrong places -- an output
# prefix, a CLI schema, a tool call. The reply is text the agent already read; it is evidence
# about the failure to nobody.
#
# meiva:link base/lm/harness/docs/harness.md

from __future__ import annotations

from base.api_contracts.harness.arp.events import TurnCompleted
from base.lm.harness.engine import HarnessTurn

__all__ = [
    "ERROR_SUMMARY_LIMIT",
    "sanitize_error_text",
    "session_recycle_reason",
]

ERROR_SUMMARY_LIMIT = 1000


_AUTH_RECYCLE_PHRASES = (
    "authentication_failed",
    "failed to authenticate",
    "login reached its time limit",
    "claude auth login",
    "oauth token has expired",
    "oauth token expired",
)


# meiva:note
# A long-lived CLI subprocess caches OAuth credentials in memory: when the host refreshes Keychain
# credentials externally, that subprocess keeps rejecting turns with `authentication_failed` until
# recycled. Only declared error fields (never assistant reply prose) can trigger retirement so a
# turn that merely discusses auth errors is never mistaken for a broken session.
def session_recycle_reason(turn: HarnessTurn | TurnCompleted) -> str | None:
    if not turn.is_error or turn.interrupted or _request_blocked_before_api(turn):
        return None
    if turn.error_code is not None and turn.error_code.strip().lower() == "authentication_failed":
        return "session authentication failed"
    if turn.api_error_status == 401:
        return "session authentication failed"
    for candidate in turn.errors:
        lowered = candidate.lower()
        if any(phrase in lowered for phrase in _AUTH_RECYCLE_PHRASES):
            return "session authentication failed"
    return None


# meiva:note
# Trim an error summary and cap its length so persisted diagnostics stay bounded.
def sanitize_error_text(value: str, *, limit: int = ERROR_SUMMARY_LIMIT) -> str:
    text = value.strip()
    if limit > 3 and len(text) > limit:
        return text[: limit - 3].rstrip() + "..."
    return text[:limit]


_BLOCKED_REQUEST_PHRASES = ("request not allowed", "blocked before reaching")


def _request_blocked_before_api(turn: HarnessTurn | TurnCompleted) -> bool:
    if turn.api_error_status != 403:
        return False
    return any(
        phrase in text.lower() for text in turn.errors for phrase in _BLOCKED_REQUEST_PHRASES
    )
