"""The strict per-message inbox delivery choice shared by wire contracts and the inbox."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated

from pydantic import BeforeValidator


# meiva:note
# The sender's per-message delivery choice. `steer` joins a running turn when the harness can
# steer (the default); `queue` waits for the running turn to end and becomes part of the next
# turn's input. With no running turn both deliver the same way.
class InboxDelivery(StrEnum):
    STEER = "steer"
    QUEUE = "queue"


def parse_inbox_delivery(value: object) -> InboxDelivery:
    if isinstance(value, InboxDelivery):
        return value
    try:
        return InboxDelivery(value)
    except (TypeError, ValueError):
        raise ValueError("delivery must be steer or queue") from None


# Pydantic strict models receive JSON strings as Python strings; this accepts the enum value
# from either mode and still fails fast on any other value.
StrictInboxDelivery = Annotated[InboxDelivery, BeforeValidator(parse_inbox_delivery)]


def delivery_argument(delivery: InboxDelivery | None) -> dict[str, InboxDelivery]:
    """Forward a wire delivery choice, or let InboundRequest apply its default when omitted."""
    return {} if delivery is None else {"delivery": delivery}
