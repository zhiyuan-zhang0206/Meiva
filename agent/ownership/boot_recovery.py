from loguru import logger
from psycopg import AsyncConnection, sql
from psycopg.rows import TupleRow, class_row

from agent.ownership.inbound import queue_restart_note
from agent.ownership.lifecycle_plan import ResumeNote
from base.agents.incarnation.lifecycle_commands import COMPLETED_TERMINATE, after_external_terminate
from base.agents.incarnation.write_lease import lock_owner
from base.agents.messages.kwargs import NoteTag
from base.agents.runtime_events.boundaries import dangling_turns, repair_turn_boundaries
from base.db.protocols import AsyncConnectionLike
from base.db.rows import IdRow
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.deploy.lifecycle.host_exit_message import HOST_RESTART_SOURCE
from base.deploy.schema.forward_markers import RUNTIME_TIMELINE_INDEX

_INTERRUPTED_TURN_NOTE = ResumeNote(
    "The agent host stopped while your turn was unfinished. Continue from the last durable "
    "checkpoint. Check the outcome of interrupted work before repeating it.",
    HOST_RESTART_SOURCE,
    NoteTag.LIFECYCLE_RESTART.value,
)


async def _release_or_terminate_owns_turn(conn: AsyncConnection[TupleRow], agent_id: int) -> bool:
    row = await (
        await conn.execute(
            sql.SQL(
                "SELECT EXISTS ("
                "SELECT 1 FROM inbound_messages m WHERE m.agent_id = a.id AND m.kind = 'terminate' "
                "AND (m.status = 'claimed' OR (m.status = 'pending' AND {after_terminate}))"
                ") OR EXISTS ("
                "SELECT 1 FROM inbound_messages t WHERE t.agent_id = a.id AND {completed} "
                "AND t.claimed_at >= a.last_admission_at"
                ") OR EXISTS ("
                "SELECT 1 FROM audit_events e WHERE e.agent_id = a.id "
                "AND e.event_name = 'agent_release' AND e.recorded_at >= a.last_admission_at"
                ") FROM agents_meta a WHERE a.id = %s"
            ).format(
                completed=sql.SQL(COMPLETED_TERMINATE),
                after_terminate=sql.SQL(after_external_terminate("m")),
            ),
            (agent_id,),
        )
    ).fetchone()
    return row == (True,)


async def _lock_owned_idle_agent(conn: AsyncConnectionLike, agent_id: int, machine: str) -> bool:
    owner = await lock_owner(conn, agent_id)
    return (
        owner is not None
        and owner.machine == machine
        and owner.status == "idling"
        and owner.owner is not None
    )


# meiva:link services/agent_runner/agent_host/lifecycle/docs/graceful-exit.md
async def recover_interrupted_turns_at_start(
    pool: AsyncConnectionSource, machine: str
) -> list[int]:
    async with async_write_transaction(pool) as conn:
        async with conn.cursor(row_factory=class_row(IdRow)) as cur:
            _ = await cur.execute(
                "UPDATE agents_meta SET status = 'idling' "
                "WHERE status = 'running' AND machine = %s RETURNING id",
                (machine,),
            )
            running = {row.id for row in await cur.fetchall()}
        schema = await conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name=%s", (RUNTIME_TIMELINE_INDEX,)
        )
        indexed = await schema.fetchone() is not None
        open_turns = await dangling_turns(conn, machine=machine) if indexed else []
        recovered = set(running)
        for agent_id in sorted(running | {turn.agent_id for turn in open_turns}):
            if agent_id not in running and not await _lock_owned_idle_agent(
                conn, agent_id, machine
            ):
                continue
            repaired = await repair_turn_boundaries(conn, agent_id) if indexed else None
            if agent_id not in running and repaired is None:
                continue
            recovered.add(agent_id)
            if not await _release_or_terminate_owns_turn(conn, agent_id):
                await queue_restart_note(
                    conn, agent_id, _INTERRUPTED_TURN_NOTE, continuing_turn=True
                )
    if running:
        logger.info(
            "hosted start: settled {n} running row(s) {ids}",
            event="host_stale_running_settled",
            n=len(running),
            ids=sorted(running),
        )
    return sorted(recovered)
