"""Inbound-queue primitives shared across layers.

`InboundKind` is the piece of the inbound queue that layers below the kernel
reach for: the timeline renderer matches on it and the claim node dispatches
on it. The Native host claims rows from the agent's own SQLite store and hands them over as
`ClaimedInbound`.

Wake is Redis pub/sub: `insert_inbound_message` (`base/agents/inbox/insert.py`) and the
transactionally keyed chat path (`base/agents/inbox/chat_delivery.py`) publish to
the cluster-scoped channel `<prefix>:inbound:<agent_id>`
(`base.cluster.inbound_channel`) on every inbound INSERT, and the claim node
blocks on `RedisInboundListener.wait_one(timeout=...)` (`base/events/live/redis_listener.py`)
until a publish arrives. There is no module-level channel constant because the
channel is per-agent and cluster-scoped — a hardcoded prefix would fall outside
a dev cluster's `&<prefix>:*` redis ACL grant.
"""

from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from typing import LiteralString, NamedTuple

from base.agents.messages.harness_input_key import (
    EXTERNAL_ACCEPTED_INPUTS,
    HANDBACK_COUNT_FIELD,
    HANDED_KEYS_FIELD,
    INPUT_KEY_FIELD,
    INPUT_WATERMARK_FIELD,
)
from base.host.boundary.json_values import is_object_dict
from base.native_process.runtime_incarnation import InterruptReason as InterruptReason

BROWSER_SEND_ID_KEY = "browser_send_id"


def payload_browser_send_id(payload: Mapping[str, object] | None) -> str | None:
    value = payload.get(BROWSER_SEND_ID_KEY) if payload is not None else None
    return value if isinstance(value, str) else None


# meiva:note
# ALL sees interrupts and aged restarts. FOREGROUND sees interrupts only.
# LIFECYCLE sees aged restarts only.
# meiva:link agent/graph/docs/turn-interrupts.md
class InterruptScope(StrEnum):
    ALL = "all"
    FOREGROUND = "foreground"
    LIFECYCLE = "lifecycle"


class InboundKind(StrEnum):
    """Legal values for inbound_messages.kind — in sync with the CHECK constraint in db/schema.sql.

    The retired terminate and resurrect kinds are retained for completed history.
    The claim node dispatches the kinds accepted by the live queue.
    """

    CHAT = "chat"
    SYSTEM_NOTE = "system_note"
    COMPACT_SUMMARY = "compact_summary"
    COMPACT_REQUEST = "compact_request"
    INTERRUPT = "interrupt"
    TERMINATE = "terminate"
    RESTART = "restart"
    RESURRECT = "resurrect"
    FORK = "fork"
    HEARTBEAT = "heartbeat"


DELIVERABLE_INBOUND_KINDS = (
    InboundKind.CHAT.value,
    InboundKind.SYSTEM_NOTE.value,
    InboundKind.HEARTBEAT.value,
)
EXTERNAL_LIFECYCLE_INBOUND_KINDS = (InboundKind.FORK.value,)
EXTERNAL_INBOUND_KINDS = (*DELIVERABLE_INBOUND_KINDS, *EXTERNAL_LIFECYCLE_INBOUND_KINDS)

EXTERNAL_RESERVATION_FIELD = "external_reserved_before_send"
EXTERNAL_ATTEMPT_EPOCH = "external_attempt_epoch"
EXTERNAL_DEFERRED = "harness_reconcile_deferred"
EXTERNAL_LATE_RECORD_CHECK = "external_late_record_check"
EXTERNAL_TIMELINE_PENDING = "external_timeline_pending"
EXTERNAL_TIMELINE_PICKUP = "external_timeline_pickup"
EXTERNAL_STDIN_CONTINUATION = "external_stdin_continuation"
EXTERNAL_CONTINUATION_WORK = "external_stdin_continuation_work"


def external_claim_epoch_matches(payload: LiteralString, epoch: LiteralString) -> LiteralString:
    return (
        f"({payload}->>'{EXTERNAL_ATTEMPT_EPOCH}' IS NULL "
        f"OR {payload}->'{EXTERNAL_RESERVATION_FIELD}' = 'true'::jsonb "
        f"OR {payload}->'{EXTERNAL_ATTEMPT_EPOCH}' = to_jsonb({epoch}))"
    )


def external_claim_matches_active_epoch(alias: LiteralString) -> LiteralString:
    return external_claim_epoch_matches(
        f"{alias}.payload",
        f"(SELECT e.seq FROM agent_harness_epochs e WHERE e.agent_id={alias}.agent_id "  # noqa: S608
        "AND e.ended_at IS NULL)",
    )


def external_continuation_ready(alias: LiteralString) -> LiteralString:
    work = f"{alias}.payload->'external_stdin_continuation_work'"
    return (
        f"({work}->>'state'='planned' OR ("  # noqa: S608
        f"{work}->>'state' IN ('dispatching','receipt','unknown') AND "
        f"({work}->>'deadline')::timestamptz <= statement_timestamp())) "
        f"AND EXISTS (SELECT 1 FROM agent_harness_epochs e WHERE e.agent_id={alias}.agent_id "
        f"AND e.ended_at IS NULL AND e.seq=({work}->>'epoch')::int "
        f"AND e.session_id IS NOT DISTINCT FROM {work}->>'session')"
    )


# meiva:note
# Payload flag marking a passive system_note (e.g., host update/stop/restart explanation
# recorded for idle agents): delivered on the agent's next real wake without triggering a
# wake scan, suppressing heartbeats, or resetting heartbeat backoff.
PASSIVE_INBOUND_KEY = "passive"


def not_passive_inbound(table_alias: LiteralString = "") -> LiteralString:
    prefix = f"{table_alias}." if table_alias else ""
    return f"NOT COALESCE(({prefix}payload -> 'passive') = 'true'::jsonb, false)"


# meiva:link base/agents/messages/docs/chat_delivery.md
def business_inbound_payload(
    column: LiteralString = "payload", *, receipt: bool = False
) -> LiteralString:
    native = (
        f"CASE WHEN {column}->>'native_claim_lease' IS NOT NULL THEN NULLIF("
        f"{column} - ARRAY['native_claim_lease', 'native_execution_unknown', "
        "'harness_reconcile_deferred', 'external_timeline_pending'], '{}'::jsonb) "
        f"ELSE {column} END"
    )
    if not receipt:
        return native
    runtime_fields = (
        EXTERNAL_ACCEPTED_INPUTS,
        EXTERNAL_ATTEMPT_EPOCH,
        EXTERNAL_CONTINUATION_WORK,
        EXTERNAL_DEFERRED,
        EXTERNAL_LATE_RECORD_CHECK,
        EXTERNAL_RESERVATION_FIELD,
        EXTERNAL_STDIN_CONTINUATION,
        EXTERNAL_TIMELINE_PENDING,
        EXTERNAL_TIMELINE_PICKUP,
        HANDBACK_COUNT_FIELD,
        HANDED_KEYS_FIELD,
        INPUT_KEY_FIELD,
        INPUT_WATERMARK_FIELD,
    )
    names = ", ".join(f"'{name}'" for name in runtime_fields)
    return (
        f"CASE WHEN jsonb_typeof({column}) = 'object' THEN "
        f"NULLIF(({native}) - ARRAY[{names}], '{{}}'::jsonb) ELSE {column} END"
    )


# meiva:note
# One inbound row handed to the claim node; the Native inbox reads it from the agent's SQLite store.
#
# `source` is the message channel ('system' / 'user' / 'agent:N' / 'watcher:N' / 'schedule:N' etc.); the
# claim node uses it via `base/agents/messages/envelope.py:wrap_inbound` to add an envelope
# prefix for kind='chat'; lifecycle kinds directly assemble the marker text
# without going through wrap_inbound.
class ClaimedInbound(NamedTuple):
    id: int
    agent_id: int
    content: str
    kind: str
    source: str
    payload: dict[str, object] | None = None
    created_at: datetime | None = None
    claimed_at: datetime | None = None
    # meiva:note
    # Internal dispatch fact: the claimed restart command.
    durable_lifecycle: bool = False
    trace_context: dict[str, object] | None = None

    # meiva:note
    # The eight `RETURNING` columns of a claim, matched by type rather than trusted: a row of
    # another shape fails here, naming the class, instead of carrying an unchecked value into the
    # envelope the claim node builds from it. `payload` is jsonb, which psycopg hands back as a
    # `dict` of whatever the writer put there, so it goes through `is_object_dict`.
    @classmethod
    def from_row(cls, row: tuple[object, ...]) -> "ClaimedInbound":
        carrier = row[8] if len(row) > 8 else None
        match row[:8]:
            case (
                int() as id_,
                int() as agent_id,
                str() as content,
                str() as kind,
                str() as source,
                object() as raw_payload,
                object() as raw_created,
                object() as raw_claimed,
            ) if (
                (raw_payload is None or is_object_dict(raw_payload))
                and (raw_created is None or isinstance(raw_created, datetime))
                and (raw_claimed is None or isinstance(raw_claimed, datetime))
            ):
                return cls(
                    id_,
                    agent_id,
                    content,
                    kind,
                    source,
                    raw_payload,
                    raw_created,
                    raw_claimed,
                    trace_context=carrier if is_object_dict(carrier) else None,
                )
            case _:
                raise TypeError("a claimed inbound row has columns of unexpected types")
