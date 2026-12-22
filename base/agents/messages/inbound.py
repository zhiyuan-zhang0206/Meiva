"""Inbound-queue primitives shared across layers.

`InboundKind` is the piece of the inbound queue that layers below the kernel
reach for: the timeline renderer matches on it and the claim node dispatches
on it. The Meiva Harness host claims rows from the agent's own SQLite store and hands them over as
`ClaimedInbound`.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import NamedTuple
from uuid import UUID

from base.native_process.runtime_incarnation import InterruptReason as InterruptReason

BROWSER_SEND_ID_KEY = "browser_send_id"


def payload_browser_send_id(payload: Mapping[str, object] | None) -> str | None:
    value = payload.get(BROWSER_SEND_ID_KEY) if payload is not None else None
    return value if isinstance(value, str) else None


# meiva:note
# ALL sees interrupts and aged restarts. FOREGROUND sees interrupts only.
# LIFECYCLE sees aged restarts only.
# meiva:link meiva_harness/agent/graph/docs/turn-interrupts.md
class InterruptScope(StrEnum):
    ALL = "all"
    FOREGROUND = "foreground"
    LIFECYCLE = "lifecycle"


class InboundKind(StrEnum):
    """Legal values for the live inbound queue kinds.

    The claim node dispatches the kinds accepted by the live queue.
    """

    CHAT = "chat"
    SYSTEM_NOTE = "system_note"
    COMPACT_REQUEST = "compact_request"
    INTERRUPT = "interrupt"
    RESTART = "restart"
    HEARTBEAT = "heartbeat"


# meiva:note
# Payload flag marking a passive system_note (e.g., host update/stop/restart explanation
# recorded for idle agents): delivered on the agent's next real wake without triggering a
# wake scan, suppressing heartbeats, or resetting heartbeat backoff.
PASSIVE_INBOUND_KEY = "passive"


@dataclass(frozen=True, slots=True)
class InboundPeer:
    alias: int | None = None
    label: str | None = None
    schedule_id: str | None = None


# meiva:note
# One inbound row handed to the claim node; the Meiva Harness inbox reads it from the agent's SQLite store.
#
# The claim node uses `source` to frame free human chat and MMH system notes. Lifecycle kinds
# build their own system notes; pending question replies use the `reply` source.
class ClaimedInbound(NamedTuple):
    id: int
    agent_id: UUID
    content: str
    kind: str
    source: str
    payload: dict[str, object] | None = None
    created_at: datetime | None = None
    claimed_at: datetime | None = None
    # meiva:note
    # Internal dispatch fact: the claimed restart command.
    durable_lifecycle: bool = False
    peer: InboundPeer | None = None
    attachment_notice: str | None = None
