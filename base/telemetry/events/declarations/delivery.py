"""Inbound message delivery watchdog events."""

from __future__ import annotations

from typing import TypedDict

from base.telemetry.events.vocabulary import EventSpec, telemetry_event


class DeliveryStalled(TypedDict):
    """`delivery_stalled` payload — services/wake/delivery_watchdog/daemon.py."""

    inbound_id: int
    age_s: float


# meiva:note
# A turn that faulted before it produced any text: the inbounds that started it are consumed by the
# queue's at-most-once rule and can never become a reply. `reason` is the harness's own sentence
# (the registered `turn_fault_lost_inbound` event is what makes that loss countable).
class TurnFaultLostInbound(TypedDict):
    harness: str
    turn_key: str
    inbound_ids: list[int]
    reason: str


EVENTS: dict[str, EventSpec] = {
    "turn_fault_lost_inbound": telemetry_event(
        "turn_fault_lost_inbound",
        "a harness turn faulted before producing any text; the inbounds that started it were "
        "consumed and are never redelivered",
        payload=TurnFaultLostInbound,
        tier="anomaly",
        site="agent/graph/claim/lost_turn.py:report_lost_turn",
    ),
    "delivery_stalled": telemetry_event(
        "delivery_stalled",
        "delivery backlog",
        payload=DeliveryStalled,
        tier="anomaly",
        site="services/wake/delivery_watchdog/daemon.py:_alert_stalled",
    ),
}
