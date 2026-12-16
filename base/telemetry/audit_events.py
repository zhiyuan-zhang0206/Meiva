"""Audit-event entry point — the category=audit side of the unified event stream.

Every agent operation (spawn, send_message, terminate, compact, status_change,
skill_invoked, ...) is an audit event, and Postgres is its system of record: the
``audit_events`` table is append-only and permanent
(docs/decisions/data/database/2026-10-02-audit-events-in-postgres.md). Loki receives the same event through the unified emitter
(`base.telemetry`) as a projection that sheds under overload, truncates long
lines and expires after Loki's 7-day retention; losing the projection loses no record.

The primitives that record an event, one of which every audit emit site must use
(`scripts/content_lint/lint_audit_record.py` enforces it):

- :func:`record_audit` / :func:`record_audit_async` — INSERT inside the caller's
  own transaction, so the row commits or rolls back with the business write.
  The caller emits the returned event after its commit.
- :func:`record_audit_standalone` / :func:`record_audit_standalone_async` — for
  a producer that owns no transaction (the effect already happened, or another
  process owns it): one short write transaction, then the emit. A failed write
  raises; it is never degraded to a projection-only emit.
- :func:`record_audit_reported` / :func:`record_audit_reported_async` — the same
  for the few producers that must not fail their caller (an agent-facing tool
  call that already succeeded): a failed write is reported loudly instead.

An event is built with :func:`prepare_event_log`. The one audit event not recorded
here is the `.env` write audit, whose record is the per-home JSONL
(docs/decisions/runtime/config/2026-10-02-env-write-audit-stays-local.md).

Payload tiering
---------------
`payload` is a per-``event_type`` JSON bag whose inner shape is deliberately
left as ``dict`` for most events: they feed display surfaces only (the admin
event log and relationship reads — which branch on the ``event_type`` column,
never on payload contents) so a drifted key degrades a rendering, not a
decision. A payload is modeled (a ``BaseModel`` below) only when a downstream
program *branches on its contents*, where a silent key drift would change
behavior. Today that is exactly one event type: ``skill_invoked`` (see
``SkillInvokedPayload``), read by the self-evolution collector for skill
attribution. Add a model here when — and only when — a new consumer starts
branching on a payload's fields; do not model display-only events.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict

from base import telemetry


class SkillInvokedPayload(BaseModel):
    """Payload of a ``skill_invoked`` audit event — the one payload a
    downstream program branches on.

    The self-evolution collector attributes skills to an agent run by reading
    ``skill`` for rows whose ``invocation_depth`` is ``"loaded"`` (active
    access). Producer (``meiva.skills``) and that consumer share this one shape
    instead of stringly-typed dict access. See the module docstring for the tiering rule.
    """

    model_config = ConfigDict(frozen=True)

    skill: str
    identifier: str
    invocation_depth: Literal["loaded"]


def prepare_event_log(
    *,
    event_type: str,
    agent_id: int | None,
    source: str,
    target_agent_id: int | None = None,
    payload: Mapping[str, object] | None = None,
    machine_reader: Callable[[], str] | None = None,
) -> telemetry.Event:
    """Construct one audit event (category=audit) without recording or emitting it.

    Pass it, after any session tagging, to one of the `record_audit*` primitives,
    which write it to `audit_events` and emit the same bytes to the unified
    stream after the commit. An event_type with no EventSpec in the registry
    raises ValueError (fail-fast, R2-C).

    Args:
        event_type: a registered category=audit event name.
        agent_id: the primary agent this event is about; None for a
            service-level event with no agent (e.g. an MCP tool call from an
            external client).
        source: who triggered the event — 'agent:<N>', 'user', 'system', 'self'.
        target_agent_id: for directed operations — the other agent. For
            send_message `agent_id` is the recipient and `target_agent_id` the
            sender (the same agent as `source`); for spawn the spawner; for fork
            the FORK SOURCE — the lineage parent, never the executor; the executor
            is `source`, see the fork-lineage ruling 2026-08-28. A dangling
            reference is recorded as-is; readers join against the live agents
            set and drop unknown ids.
        payload: optional JSON-serializable dict with operation-specific data.
            Left untyped on purpose; see the module docstring's payload tiering
            rule for when an event's payload gets a model instead.
    """
    from base.api_contracts.caller_identity import caller_payload

    return telemetry.prepare_event(
        "audit",
        event_type,
        level="info",
        agent_id=agent_id,
        source=source,
        target_agent_id=target_agent_id,
        attributes=caller_payload(source, payload),
        machine_reader=machine_reader,
    )
