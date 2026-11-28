"""Durable gates consulted before an automatic resurrection.

The `ops.lifecycle` door re-exports these gates. Each function answers
one question about agents_meta / inbound_messages state — may an automatic
wake proceed? — and each is its own durable policy: the recovery breaker
(consecutive permanent provider rejections) and the system-notice source
(notifications never resurrect); a successful resurrection also clears any
recorded wake suppression.
Read failures propagate: a failed read must never degrade into a wake the
policy forbids.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from psycopg import sql

from base.agents.incarnation.lifecycle_commands import is_system_notice_source
from base.agents.recovery.breaker import RECOVERY_BREAKER_CLEAR, SUPPRESS_REASON_PERMANENT_REJECT
from base.api_contracts.agent_contract import AgentNotFound
from base.db import Database
from base.db.rows import query_one


# meiva:note
# The wake trigger's kind, source and JSON payload, named as `inbound_messages` names them.
@dataclass(frozen=True)
class _Trigger:
    kind: str
    source: str
    payload: Mapping[str, object] | None


def recovery_halted(db: Database, agent_id: int) -> bool:
    """Whether the recovery circuit breaker is tripped for `agent_id`.

    The durable gate is `permanent_reject_streak` (>= the halt threshold after
    consecutive permanent provider rejections) — NOT the wake-suppression
    window, which a claim clears by design; only the streak can carry an
    until-human halt (task #3617)."""
    with db.connect() as conn:
        row = conn.execute(
            sql.SQL("SELECT NOT ({}) FROM agents_meta WHERE id=%s").format(
                sql.SQL(RECOVERY_BREAKER_CLEAR)
            ),
            (agent_id,),
        ).fetchone()
    if row is None:
        raise AgentNotFound(f"agent {agent_id} does not exist")
    return row[0] is True


def system_notice_source_of_trigger(
    db: Database, agent_id: int, trigger_inbound_id: int
) -> str | None:
    """The trigger's `source` when it is a system-family chat notice — those
    never resurrect their owner (user ruling 2026-08-27; task #3687) — else
    None.

    Historical recovery markers do not grant an exception.

    No row, a non-chat kind, or any other source returns None so the caller
    proceeds on the normal resurrect path; the home runner's final CAS still
    adjudicates stale work. A DB read failure propagates: a failed read must
    not be silently swallowed into a "skip" (the suppression / breaker checks
    above fail loudly the same way).
    """
    with db.connect() as conn:
        row = query_one(
            conn,
            _Trigger,
            "SELECT kind, source, payload FROM inbound_messages WHERE id=%s AND agent_id=%s",
            (trigger_inbound_id, agent_id),
        )
    if row is None:
        return None
    if row.kind == "chat" and is_system_notice_source(row.source, row.payload):
        return row.source
    return None


def clear_wake_suppression(db: Database, agent_id: int) -> None:
    with db.connect() as conn:
        _ = conn.execute(
            sql.SQL(
                "UPDATE agents_meta SET wake_suppressed_until=NULL, wake_suppress_reason=NULL "
                "WHERE id=%s AND wake_suppressed_until IS NOT NULL "
                "AND {} AND wake_suppress_reason IS DISTINCT FROM %s"
            ).format(sql.SQL(RECOVERY_BREAKER_CLEAR)),
            (agent_id, SUPPRESS_REASON_PERMANENT_REJECT),
        )
