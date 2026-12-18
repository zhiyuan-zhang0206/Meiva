"""Inbound-queue primitives shared across layers.

`InboundKind` is the piece of the inbound queue that layers below the kernel
reach for: the timeline renderer matches on it and the claim node dispatches
on it. The Native host claims rows from the agent's own SQLite store and hands them over as
`ClaimedInbound`.
"""

from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from typing import NamedTuple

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


EXTERNAL_ATTEMPT_EPOCH = "external_attempt_epoch"


# meiva:note
# Payload flag marking a passive system_note (e.g., host update/stop/restart explanation
# recorded for idle agents): delivered on the agent's next real wake without triggering a
# wake scan, suppressing heartbeats, or resetting heartbeat backoff.
PASSIVE_INBOUND_KEY = "passive"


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
