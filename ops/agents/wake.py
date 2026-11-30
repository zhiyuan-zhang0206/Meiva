"""Resume a terminated agent by preserving its identity and enqueuing a wake."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import LiteralString

import psycopg
from psycopg import sql

from base import telemetry
from base.agents.inbox.wake import publish_inbound_wake
from base.agents.incarnation.lifecycle_commands import (
    SYSTEM_NOTICE_SOURCE,
    TRIGGER_AFTER_KILL_COMMAND,
    supersede_lifecycle_for_resurrect,
)
from base.agents.incarnation.visibility import promote_on_human_contact
from base.agents.messages.inbound import WakeTriggerKind, validate_wake_trigger_kind
from base.agents.messages.kwargs import NoteTag
from base.agents.recovery.breaker import (
    FRESH_RECOVERY_CHAT,
    HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS,
    RECOVERY_BREAKER_CLEAR,
    clear_permanent_reject_halt_sync,
    is_operator_recovery_source,
)
from base.api_contracts.agent_contract import (
    AgentNotFound,
    AgentStatus,
    MachinePaused,
    ResurrectAlreadyAlive,
)
from base.db import Database
from base.db.rows import IdRow, query_one
from base.events.live.announce import publish_agent_updated_sync
from base.events.live.bus import EventBus
from base.log import logger
from base.telemetry.audit_events import prepare_event_log, record_audit
from ops.agents.resurrection_retry import ResurrectTriggerStaleError as ResurrectTriggerStaleError
from ops.agents.resurrection_retry import lock_active_home_machine as _lock_active_home_machine


# meiva:note
# The `status_changed_at` an `UPDATE ... RETURNING status_changed_at` of the terminated -> idling
# transition answers.
@dataclass(frozen=True)
class _StatusChange:
    status_changed_at: datetime


# meiva:note
# The locked row the gate judges.
_RESURRECTION_ROW: LiteralString = (
    "SELECT status,machine,permanent_reject_streak FROM agents_meta WHERE id = %s FOR UPDATE"
)


@dataclass(frozen=True)
class _ResurrectionFacts:
    status: str
    machine: str
    permanent_reject_streak: int


# meiva:note
# Run the one final resurrection CAS with a fully static SQL shape.
#
# The row leaves unowned: the next admission mints a fresh runtime generation.
# A trigger inbound must be pending and pass the shared kill-command fence
# (`TRIGGER_AFTER_KILL_COMMAND`): newer than every external terminate command of
# the owner, and either newer than the death or belonging to a death a command ended.
# That fence carries the case this CAS used to refuse — work that lands while the
# owner is still shutting down (including before `meiva.self.terminate()`).
def transition_terminated_to_unclaimed_idling(
    cur: psycopg.Cursor,
    agent_id: int,
    *,
    trigger_inbound_id: int | None,
    trigger_inbound_kind: WakeTriggerKind | None,
) -> datetime:
    if trigger_inbound_id is not None:
        assert trigger_inbound_kind is not None  # validated at public helper boundary  # noqa: S101
        transition_row = query_one(
            cur.connection,
            _StatusChange,
            sql.SQL(
                "UPDATE agents_meta SET status = %s, termination_source = NULL, "
                "last_turn_fatal_at = NULL, last_turn_fatal_reason = NULL, "
                "harness_exit_code = NULL, harness_exit_at = NULL, "
                "runtime_generation = NULL, runtime_owner = NULL "
                "WHERE id = %s AND status = %s "
                "AND EXISTS ("
                "  SELECT 1 FROM inbound_messages m "
                "  WHERE m.id = %s AND m.agent_id = agents_meta.id "
                "    AND m.status = 'pending' AND m.kind = %s "
                "    AND {fence} "
                "    AND {breaker} "
                ") RETURNING status_changed_at"
            ).format(
                fence=sql.SQL(TRIGGER_AFTER_KILL_COMMAND),
                breaker=sql.SQL("(NOT {} AND ({} OR {}))").format(
                    sql.SQL(SYSTEM_NOTICE_SOURCE),
                    sql.SQL(RECOVERY_BREAKER_CLEAR),
                    sql.SQL(FRESH_RECOVERY_CHAT),
                )
                if trigger_inbound_kind == "chat"
                else sql.SQL(RECOVERY_BREAKER_CLEAR),
            ),
            (
                AgentStatus.IDLING,
                agent_id,
                AgentStatus.TERMINATED,
                trigger_inbound_id,
                trigger_inbound_kind,
            ),
        )
    else:
        transition_row = query_one(
            cur.connection,
            _StatusChange,
            "UPDATE agents_meta SET status = %s, termination_source = NULL, "
            "last_turn_fatal_at = NULL, last_turn_fatal_reason = NULL, "
            "harness_exit_code = NULL, harness_exit_at = NULL, "
            "runtime_generation = NULL, runtime_owner = NULL "
            "WHERE id = %s AND status = %s RETURNING status_changed_at",
            (AgentStatus.IDLING, agent_id, AgentStatus.TERMINATED),
        )
    if transition_row is not None:
        if trigger_inbound_kind == "chat":
            clear_permanent_reject_halt_sync(cur, agent_id)
        return transition_row.status_changed_at
    cur.execute(
        "SELECT home.paused_at IS NOT NULL "
        "FROM agents_meta a JOIN machines home ON home.name = a.machine "
        "WHERE a.id = %s",
        (agent_id,),
    )
    paused_row = cur.fetchone()
    if paused_row is not None and paused_row[0] is True:
        raise MachinePaused(
            f"agent {agent_id} home machine is paused; resume it before resurrecting"
        )
    if trigger_inbound_id is not None:
        raise ResurrectTriggerStaleError(
            f"agent {agent_id} trigger work no longer qualifies for its current "
            "termination; UPDATE affected 0 rows (stale work, suppressed automatic "
            "wakes, or a tripped recovery breaker)"
        )
    raise ResurrectAlreadyAlive(
        f"agent {agent_id} was concurrently modified after SELECT; UPDATE affected 0 rows"
    )


def _resurrect_event_target(resurrected_by: str) -> int | None:
    if not resurrected_by.startswith("agent:"):
        return None
    try:
        return int(resurrected_by.removeprefix("agent:"))
    except ValueError:
        return None


# meiva:note
# Commit the wake and its accompanying input together before the host can claim either.
def _prepare_resurrect_attempt(
    db: Database,
    bus: EventBus,
    agent_id: int,
    *,
    resurrected_by: str,
    prompt: str | None,
    human_prompt: bool,
    restart_note: str | None,
    trigger_inbound_id: int | None,
    trigger_inbound_kind: WakeTriggerKind | None,
    admit: Callable[[psycopg.Connection], None] | None,
) -> telemetry.Event:
    with db.write_transaction() as conn, conn.cursor() as cur:
        latched_machine = _lock_active_home_machine(cur, agent_id)
        row = query_one(conn, _ResurrectionFacts, _RESURRECTION_ROW, (agent_id,))
        if row is None:
            raise AgentNotFound(f"agent {agent_id} does not exist")
        if row.machine != latched_machine:
            raise ResurrectTriggerStaleError("resurrection placement changed after pause latch")
        current = AgentStatus(row.status)
        operator = trigger_inbound_id is None and is_operator_recovery_source(
            resurrected_by, agent_id
        )
        retry_idling = (
            operator
            and current is AgentStatus.IDLING
            and row.permanent_reject_streak >= HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS
        )
        if current is not AgentStatus.TERMINATED and not retry_idling:
            raise ResurrectAlreadyAlive(
                f"agent {agent_id} is in {current.value!r} state, not 'terminated'"
            )
        if admit is not None:
            admit(conn)
        if current is AgentStatus.TERMINATED:
            resurrect_id = _insert_resurrection_inbound(conn, agent_id, resurrected_by)
            supersede_lifecycle_for_resurrect(conn, agent_id, resurrect_id)
            transition_terminated_to_unclaimed_idling(
                cur,
                agent_id,
                trigger_inbound_id=trigger_inbound_id,
                trigger_inbound_kind=trigger_inbound_kind,
            )
        if operator:
            clear_permanent_reject_halt_sync(cur, agent_id)
        if prompt is not None:
            cur.execute(
                "INSERT INTO inbound_messages (agent_id, content, kind, source, created_at) "
                "VALUES (%s, %s, 'chat', %s, clock_timestamp())",
                (agent_id, prompt, resurrected_by),
            )
            if human_prompt:
                _ = promote_on_human_contact(conn, agent_id)
        elif restart_note is not None:
            cur.execute(
                "INSERT INTO inbound_messages (agent_id, content, kind, source, created_at, payload) "
                "VALUES (%s, %s, 'system_note', %s, clock_timestamp(), "
                "jsonb_build_object('note_tag', %s::text))",
                (agent_id, restart_note, resurrected_by, NoteTag.LIFECYCLE_RESTART.value),
            )
        prepared_event = _stage_resurrect_event(
            conn,
            agent_id,
            resurrected_by,
            prompt,
        )
        conn.commit()
        publish_agent_updated_sync(bus, agent_id)
    publish_inbound_wake(db, bus, agent_id, "0")
    return prepared_event


# meiva:note
# Stamp after the lock so resurrection follows the interruption notices even
# when its transaction began before termination finished.
def _insert_resurrection_inbound(
    conn: psycopg.Connection, agent_id: int, resurrected_by: str
) -> int:
    row = query_one(
        conn,
        IdRow,
        "INSERT INTO inbound_messages (agent_id, content, kind, source, created_at, payload) "
        "VALUES (%s, '', 'resurrect', %s, clock_timestamp(), NULL) RETURNING id",
        (agent_id, resurrected_by),
    )
    if row is None:
        raise RuntimeError("resurrect lifecycle inbound INSERT returned no id")
    return row.id


def _stage_resurrect_event(
    conn: psycopg.Connection,
    agent_id: int,
    resurrected_by: str,
    prompt: str | None,
) -> telemetry.Event:
    """Stage the exact resurrection audit fact inside the owning transaction."""
    payload: dict[str, object] = {"prompt": prompt} if prompt else {}
    event = prepare_event_log(
        event_type="resurrect",
        agent_id=agent_id,
        source=resurrected_by,
        target_agent_id=_resurrect_event_target(resurrected_by),
        payload=payload,
    )
    return record_audit(conn, event)


# meiva:note
# Resume a terminated hosted incarnation for explicit or exact new input.
#
# The home machine must be unpaused. Pending triggers must be newer than
# termination and than every terminate command. A permanent provider
# error blocks background triggers; new chat clears that halt as an explicit
# attempt after the fix. Resurrection does not replay prior graph work.
def resurrect_agent(
    db: Database,
    bus: EventBus,
    agent_id: int,
    *,
    resurrected_by: str,
    prompt: str | None = None,
    human_prompt: bool = False,
    restart_note: str | None = None,
    trigger_inbound_id: int | None = None,
    trigger_inbound_kind: WakeTriggerKind | None = None,
    admit: Callable[[psycopg.Connection], None] | None = None,
) -> int:
    if prompt is not None and restart_note is not None:
        raise ValueError("provide either a resurrection prompt or a restart note")
    if (trigger_inbound_id is None) != (trigger_inbound_kind is None):
        raise ValueError("trigger inbound id and kind must be provided together")
    if trigger_inbound_kind is not None:
        trigger_inbound_kind = validate_wake_trigger_kind(trigger_inbound_kind)
    prepared_event = _prepare_resurrect_attempt(
        db,
        bus,
        agent_id,
        resurrected_by=resurrected_by,
        prompt=prompt,
        human_prompt=human_prompt,
        restart_note=restart_note,
        trigger_inbound_id=trigger_inbound_id,
        trigger_inbound_kind=trigger_inbound_kind,
        admit=admit,
    )
    telemetry.emit_prepared(prepared_event)
    logger.info(
        "agent {agent_id} resurrected by {resurrected_by}",
        event="agent_resurrected",
        agent_id=agent_id,
        resurrected_by=resurrected_by,
    )
    return agent_id
