"""The strict per-message inbox delivery choice shared by wire contracts and the inbox."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated

from pydantic import BeforeValidator


# meiva:note
# The sender's per-message delivery choice. Every message is appended to the agent's pending
# queue in arrival order. `queue` only enqueues. `steer` (the default) also asks the running
# harness to take all pending messages together at its next tool-call boundary, earlier `queue`
# rows included; messages arriving after a flush stay pending until the next `steer` or the
# turn's end. An idle agent starts one turn with its pending queue.
class InboxDelivery(StrEnum):
    STEER = "steer"
    QUEUE = "queue"


DEFAULT_INBOX_DELIVERY: InboxDelivery = InboxDelivery.STEER

# Single source of truth for the current host-schedule inbox principal prefix (Station 4 renames
# the wire principal to `host-schedule:<host>`; see docs/conventions/architecture/vocabulary.md).
HOST_SCHEDULE_PREFIX: str = "machine-schedule:"


def parse_inbox_delivery(value: object) -> InboxDelivery:
    if isinstance(value, InboxDelivery):
        return value
    try:
        return InboxDelivery(value)
    except (TypeError, ValueError):
        raise ValueError("delivery must be steer or queue") from None


def effective_inbox_delivery(value: InboxDelivery | str | None) -> InboxDelivery:
    """Normalize an omitted or stored choice to the single default (`steer`)."""
    return DEFAULT_INBOX_DELIVERY if value is None else parse_inbox_delivery(value)


# Pydantic strict models receive JSON strings as Python strings; this accepts the enum value
# from either mode and still fails fast on any other value.
StrictInboxDelivery = Annotated[InboxDelivery, BeforeValidator(parse_inbox_delivery)]


def delivery_argument(delivery: InboxDelivery | None) -> dict[str, InboxDelivery]:
    """Forward a wire delivery choice, or let InboundRequest apply its default when omitted."""
    return {} if delivery is None else {"delivery": delivery}
