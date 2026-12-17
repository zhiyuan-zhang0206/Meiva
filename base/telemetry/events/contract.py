"""Event contract registry — the single source of truth for event names.

Current structure: base/telemetry/events/docs/events.md.

``EVENTS`` is one ``EventSpec`` per event name (the OTLP LogRecord's
``event_name``): writers add one entry; producers emit through
``base.telemetry.emit`` (fail-fast on unregistered names); readers (the Grafana
panel builders) take payload keys from the derived key tuples below;
base/telemetry/events/registry.md is generated from this module.
Payload schemas and event declarations live in the domain modules of
``base/telemetry/events/declarations/``; ``load_events`` merges them and this module
derives the views.

Derived views live here and nowhere else: ``category_for_kind``,
``telemetry_events``, ``family_events``,
``payload_keys``, event tiers, plus the folded ``_LLM_ERROR_EVENTS`` family.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import get_type_hints

from base.telemetry.events.loader import load_events
from base.telemetry.events.vocabulary import LLM_ERROR_FAMILY as LLM_ERROR_FAMILY
from base.telemetry.events.vocabulary import Category as Category
from base.telemetry.events.vocabulary import EventGroupBy as EventGroupBy
from base.telemetry.events.vocabulary import EventSpec as EventSpec
from base.telemetry.events.vocabulary import EventTier as EventTier

EVENTS: dict[str, EventSpec] = load_events()


# ── derived views — the only spellings consumers may use ───────────────────


TIER_BY_EVENT: dict[str, EventTier] = {name: spec.tier for name, spec in EVENTS.items()}


def tier_for(
    event_name: str,
    category: str,
    level: str,
    *,
    tiers: Mapping[str, EventTier] = TIER_BY_EVENT,
) -> EventTier:
    """Human-facing tier for one persisted event row.

    A registered name always reads through ``TIER_BY_EVENT`` first, so a
    registry/mapping drift raises instead of silently changing the events
    page. Unknown historical names remain useful observations. The row's
    severity and category deliberately take priority over that default tier:
    warning-or-higher is an anomaly, and an audit row is a business fact.
    """
    declared = tiers[event_name] if event_name in EVENTS else None
    if level.lower() in {"warning", "error", "critical"}:
        return "anomaly"
    if category == "audit":
        return "business"
    return declared if declared is not None else "observation"


def category_for_kind(event_name: str) -> Category:
    """Declared category for `event_name`, else ``"log"`` (loguru fallback)."""
    spec = EVENTS.get(event_name)
    return spec.category if spec is not None else "log"


def telemetry_events() -> frozenset[str]:
    """Every telemetry-category event name — replaces ``_TELEMETRY_KINDS``."""
    return frozenset(name for name, spec in EVENTS.items() if spec.category == "telemetry")


def family_events(family: str) -> tuple[str, ...]:
    """Event names in `family`, declaration order — replaces the hand-copied
    ``_LLM_ERROR_EVENTS`` tuples."""
    return tuple(name for name, spec in EVENTS.items() if spec.family == family)


def payload_keys(event_name: str) -> tuple[str, ...]:
    """Declared attribute keys for `event_name` (payload TypedDict order);
    empty for untyped payloads. A key a reader needs but no producer declared
    is a contract violation, not a query detail."""
    spec = EVENTS.get(event_name)
    if spec is None or spec.payload is None:
        return ()
    return tuple(get_type_hints(spec.payload))


# ── payload key tuples — the only key spellings reader sites may use ──
# One tuple per payload-bearing event a reader consumes, derived from the payload TypedDict:
# a renamed key drops out of the tuple and every reader that indexes it fails.

LLM_USAGE_KEYS = payload_keys("llm_usage")
TURN_END_KEYS = payload_keys("turn_end")
HALT_KEYS = payload_keys("halt")
DELIVERY_STALLED_KEYS = payload_keys("delivery_stalled")
FRONTEND_INTERACTION_KEYS = payload_keys("frontend_interaction")
SDK_CALL_KEYS = payload_keys("sdk_call")
PASSIVE_RECALL_KEYS = payload_keys("passive_recall")
GATEWAY_LATENCY_KEYS = payload_keys("gateway_latency")
