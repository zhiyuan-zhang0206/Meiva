from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum

from base.api_contracts.harness.arp.events import TurnCompleted, Usage
from base.lm.harness.codex.frames import JsonObject, RequestParams, as_object, as_text
from base.lm.harness.codex.mapping import TurnFields, assistant_text, codex_error_code
from base.lm.harness.session import SessionTotals


class NotificationKind(StrEnum):
    TEXT_DELTA = "text_delta"
    ITEM_STARTED = "item_started"
    ITEM_COMPLETED = "item_completed"
    USAGE = "usage"
    RATE_LIMITS = "rate_limits"
    MODEL_REROUTED = "model_rerouted"
    SAFETY_BUFFERING = "safety_buffering"
    AUTH_RECOVERY_STARTED = "auth_recovery_started"
    AUTH_RECOVERY_COMPLETED = "auth_recovery_completed"
    TURN_STARTED = "turn_started"
    TURN_COMPLETED = "turn_completed"
    ERROR = "error"


# meiva:note
# Classify the notification envelope here. The payload of `item/started` or
# `item/completed` determines which bridge event the item produces.
# meiva:link base/lm/harness/codex/docs/codex.md
_KINDS = {
    "item/agentMessage/delta": NotificationKind.TEXT_DELTA,
    "item/started": NotificationKind.ITEM_STARTED,
    "item/completed": NotificationKind.ITEM_COMPLETED,
    "thread/tokenUsage/updated": NotificationKind.USAGE,
    "account/rateLimits/updated": NotificationKind.RATE_LIMITS,
    "model/rerouted": NotificationKind.MODEL_REROUTED,
    "model/safetyBuffering/updated": NotificationKind.SAFETY_BUFFERING,
    "modelProvider/authRecoveryStarted": NotificationKind.AUTH_RECOVERY_STARTED,
    "modelProvider/authRecoveryCompleted": NotificationKind.AUTH_RECOVERY_COMPLETED,
    "turn/started": NotificationKind.TURN_STARTED,
    "turn/completed": NotificationKind.TURN_COMPLETED,
    "error": NotificationKind.ERROR,
}


# meiva:note
# A notification this session is going to act on: what it is, which provider turn it reports on,
# and the completed turn it carries. `turn_id` is the name the message itself gives — `turnId` for
# a turn-scoped notification, the `turn` object's own id for `turn/completed` — so a message that
# names a turn this session never bound has an owner of its own and no ticket adopts it.
# An empty `turn` is every kind that carries no completed turn.
# meiva:link base/lm/harness/docs/attribution.md
@dataclass(frozen=True, slots=True)
class Inbound:
    kind: NotificationKind
    turn_id: str | None
    turn: JsonObject = field(default_factory=dict)
    explicit_parent_scope: bool = False


# meiva:note
# What an `item/*` notification asks for: the phase to report it in, and the reply an
# `item/completed` carries — `final` when the item is the turn's final answer rather than
# commentary, which is what a settled turn prefers as its text.
@dataclass(frozen=True, slots=True)
class ItemStep:
    phase: str
    text: str | None = None
    final: bool = False
    user_message_key: str | None = None


# meiva:note
# An error the server will not retry: its text, and the turn it names (None when it names none).
@dataclass(frozen=True, slots=True)
class ErrorReport:
    text: str
    turn_id: str | None
    code: str | None = None


# meiva:note
# Live diagnostics and open preview block identities for one turn.
@dataclass(frozen=True, slots=True)
class TurnRecord:
    usage: Usage = field(default_factory=Usage)
    # Desktop supplies an ordered sequence from history. The resident adapter
    # keeps only its latest diagnostic message in this slot.
    parts: tuple[str, ...] = ()
    has_final: bool = False
    denials: tuple[str, ...] = ()
    reply_blocks: frozenset[str] = frozenset()

    def with_usage(self, usage: Usage) -> TurnRecord:
        return replace(self, usage=self.usage + usage)

    def with_text(self, text: str, *, final: bool) -> TurnRecord:
        if not final and self.has_final:
            return self
        return replace(self, parts=(text,), has_final=final)

    def with_reply_item(self, kind: NotificationKind, params: RequestParams) -> TurnRecord:
        payload = as_object(params.get("item"))
        block = as_text(payload.get("id"))
        if not block or payload.get("type") != "agentMessage":
            return self
        # Commentary too: a message the Agent marks as shown is shown when it is said.
        begins_reply = kind is NotificationKind.ITEM_STARTED and payload.get("delivery", "") is None
        blocks = self.reply_blocks
        return replace(self, reply_blocks=blocks | {block} if begins_reply else blocks - {block})

    def with_denial(self, denial: str) -> TurnRecord:
        return replace(self, denials=(*self.denials, denial))

    @property
    def text(self) -> str:
        return "\n".join(self.parts).strip()


@dataclass(frozen=True, slots=True)
class Settlement:
    completed: TurnCompleted
    totals: SessionTotals


# meiva:note
# One app-server connection serves one thread, and a notification naming another one belongs to work
# this session never asked for: a sub-agent thread, or a thread the CLI opened for itself. A turn-scoped
# notification names the bound parent thread before it is eligible for dispatch.
# meiva:link base/lm/harness/docs/attribution.md
def inbound(method: str, params: RequestParams, *, session_id: str | None) -> Inbound | None:
    kind = _KINDS.get(method)
    if kind is None:
        return None
    thread_id = as_text(params.get("threadId"))
    if thread_id is not None and thread_id != session_id:
        return None
    if kind is NotificationKind.TURN_COMPLETED:
        turn = as_object(params.get("turn"))
        turn_id = as_text(turn.get("id")) or ""
        return Inbound(kind, turn_id, turn, explicit_parent_scope=bool(thread_id and turn_id))
    turn_id = as_text(params.get("turnId"))
    return Inbound(kind, turn_id, explicit_parent_scope=bool(thread_id and turn_id))


def user_message_key(kind: NotificationKind, payload: RequestParams) -> str | None:
    if kind is NotificationKind.ITEM_COMPLETED and payload.get("type") == "userMessage":
        return as_text(payload.get("clientId"))
    return None


def item(kind: NotificationKind, params: RequestParams) -> ItemStep:
    completed = kind is NotificationKind.ITEM_COMPLETED
    payload = as_object(params.get("item"))
    text = assistant_text(payload) if completed else None
    return ItemStep(
        phase="completed" if completed else "started",
        text=text,
        final=text is not None and assistant_text(payload, final_only=True) is not None,
        user_message_key=user_message_key(kind, payload),
    )


def error_report(params: RequestParams) -> ErrorReport | None:
    if bool(params.get("willRetry", False)):
        return None
    error = as_object(params.get("error"))
    message = as_text(error.get("message")) or "app-server reported an error"
    return ErrorReport(message, as_text(params.get("turnId")), codex_error_code(error))


# meiva:note
# The server status settles the outcome. Token usage and the last reply are diagnostics.
def settle(
    *,
    turn_id: str,
    session_id: str | None,
    turn: RequestParams,
    record: TurnRecord,
    totals: SessionTotals,
) -> Settlement:
    fields = TurnFields.parse(turn)
    interrupted = fields.status == "interrupted"
    is_error = fields.status in {"failed", "interrupted"} or fields.error_message is not None
    completed = TurnCompleted(
        turn_id=turn_id,
        session_id=session_id,
        text=record.text,
        subtype=fields.status,
        is_error=is_error,
        interrupted=interrupted,
        stop_reason=fields.error_message,
        error_code=fields.error_code,
        num_turns=1,
        duration_ms=fields.duration_ms,
        usage=record.usage,
        cost_usd=None,
        cumulative_cost_usd=None,
        permission_denials=record.denials,
    )
    return Settlement(completed=completed, totals=totals.with_turn(record.usage, None))
