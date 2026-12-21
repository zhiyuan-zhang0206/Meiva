from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from base.api_contracts.harness.arp.events import HarnessCause, TurnOrigin, Usage
from base.lm.harness.session.transcript.entries import AnomalyKind, Order, ToolStatus

# meiva:note
# What the projection hands the writer: timeline item drafts in the existing `TimelineItem` kind
# vocabulary (the values below are asserted equal to its `kind` literals by a test), what became of the
# inputs we sent, which turns the record shows and how they ended, and what the parser could not use.
# A draft is not an item: the writer assigns the item id and position, resolves reply visibility with
# `resolve_agent_reply` (which lives above this package) and renders a tool call's payload.
# meiva:link base/lm/harness/docs/transcript-projection.md


class DraftKind(StrEnum):
    USER_MESSAGE = "user_message"
    ASSISTANT_MESSAGE = "assistant_message"
    REASONING = "reasoning"
    TOOL_CALL = "tool_call"
    TOOL_CALL_OUTPUT = "tool_call_output"
    SYSTEM_NOTE = "system_note"

    @property
    def is_top_level(self) -> bool:
        return self in (DraftKind.USER_MESSAGE, DraftKind.ASSISTANT_MESSAGE)


# meiva:note
# `key` is the idempotency key the store keeps unique. `order` is the entry's position inside its own record and `slot`
# orders the several drafts one entry produces; the writer appends drafts in the order they arrive, so neither
# is a global position. For `agent_code` the payload is empty and
# `tool_name` / `tool_input` carry the call, for the writer to render; `tool_use_id` ties a call to its
# output. `part_ref` names the original
# inbound message an `inbound_chat` draft shows. `complete` is False for text the model did not finish.
@dataclass(frozen=True, slots=True, kw_only=True)
class TimelineDraft:
    key: str
    kind: DraftKind
    payload: str
    order: Order
    slot: int = 0
    record: str
    turn: str | None
    at: str | None = None
    source: str | None = None
    tool_use_id: str | None = None
    tool_name: str | None = None
    tool_input: Mapping[str, object] | None = None
    tool_status: ToolStatus | None = None
    part_ref: str | None = None
    images: tuple[str, ...] = ()
    reasoning_ms: int | None = None
    exec_ms: int | None = None
    complete: bool = True
    block: str | None = None


# meiva:note
# One original inbound message inside what was sent as a single input: `ref` is the writer's own name
# for it (an inbound row id), `images` the writer's own references to its images.
@dataclass(frozen=True, slots=True)
class InboundPart:
    ref: str
    text: str
    images: tuple[str, ...] = ()


# meiva:note
# The table of what we sent: one input is one `SentInput`, with the id the CLI will keep for it, the
# whole text as it was sent (for a record that keeps no id) and the original messages it carried.
@dataclass(frozen=True, slots=True)
class SentInput:
    key: str
    wire_id: str
    text: str
    parts: tuple[InboundPart, ...]


class MatchBasis(StrEnum):
    WIRE_ID = "wire_id"
    TEXT = "text"


# meiva:note
# The one delivery rule: an input is delivered when the record shows it. `basis` says how it was
# recognised (the id, or, for a record with none, the text in send order).
@dataclass(frozen=True, slots=True)
class Delivery:
    input_key: str
    basis: MatchBasis
    joined_running_turn: bool
    turn: str | None
    entry_key: str


@dataclass(frozen=True, slots=True)
class TurnObserved:
    turn: str
    origin: TurnOrigin
    cause: HarnessCause | None


@dataclass(frozen=True, slots=True)
class TurnClosed:
    turn: str
    reason: str
    offset: int | None = None


@dataclass(frozen=True, slots=True)
class UsageTally:
    usage: Usage
    messages: int
    reliable: bool


# meiva:note
# One model message's spend, reported once, when the projection first reads it: `record` says whose it is (the
# main record or a sub-agent's), so a sub-agent's tokens stay apart from the main turn figure. `reliable` is
# False for a message cut short.
@dataclass(frozen=True, slots=True)
class MessageUsage:
    record: str
    message_ref: str
    turn: str | None
    usage: Usage
    model: str | None
    reliable: bool


@dataclass(frozen=True, slots=True)
class AnomalyReport:
    anomaly: AnomalyKind
    detail: str
    entry_key: str


# meiva:note
# An input of ours that the record shows a second time after it was already delivered: the CLI ran it
# again. Claude Code de-duplicates a resent uuid across `--resume` only when the earlier copy is a `user`
# row, so an input it absorbed mid-turn (an `attachment/queued_command`) and that was sent again runs twice.
# The projection reports it and attributes nothing to it; whoever redelivers inputs checks the record first.
@dataclass(frozen=True, slots=True)
class Redelivery:
    input_key: str
    turn: str | None
    entry_key: str


@dataclass(frozen=True, slots=True)
class Projection:
    drafts: tuple[TimelineDraft, ...] = ()
    deliveries: tuple[Delivery, ...] = ()
    unmatched_inputs: tuple[str, ...] = ()
    turns_observed: tuple[TurnObserved, ...] = ()
    turns_closed: tuple[TurnClosed, ...] = ()
    anomalies: tuple[AnomalyReport, ...] = ()
    usage: tuple[MessageUsage, ...] = ()
    active_turn: str | None = None
    redelivered: tuple[Redelivery, ...] = ()
