# meiva:note
# Serialize queue mutation with the admitted consumer's runtime authority.
# Foreground stop closure uses the runtime writer lock already held by the release transaction.

from typing import Literal, LiteralString

from agent.ownership.lifecycle_plan import (
    ResumeNote,
    owns_inbound_row,
)
from agent.ownership.lifecycle_plan import (
    RuntimeOwnershipLostError as RuntimeOwnershipLostError,
)
from base.agents.incarnation.lifecycle_commands import (
    CLOSE_NATIVE_FOREGROUND_STOPS,
    CONSUME_LEGACY_NATIVE_CLAIMS,
)
from base.agents.incarnation.write_lease import lock_owner, lock_runtime_writer
from base.agents.messages.inbound import EXTERNAL_RESERVATION_FIELD, not_passive_inbound
from base.agents.messages.kwargs import NoteTag
from base.db.protocols import AsyncConnectionLike
from base.deploy.lifecycle.host_exit_message import HOST_RESTART_SOURCE
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError


async def lock_inbound_owner(
    conn: AsyncConnectionLike,
    agent_id: int,
    *,
    incarnation: RuntimeIncarnation | None,
    stacklevel: int = 1,
) -> None:
    if incarnation is not None:
        try:
            _ = await lock_runtime_writer(
                conn, incarnation.require_agent(agent_id), stacklevel=stacklevel + 1
            )
        except StaleIncarnationError as exc:
            raise RuntimeOwnershipLostError(
                f"agent {agent_id} no longer owns its runtime row"
            ) from exc
        return
    row = await lock_owner(conn, agent_id, stacklevel=stacklevel + 1)
    if (
        row is not None
        and not row.requires_lease
        and owns_inbound_row((row.generation, row.owner, row.status), incarnation=None)
    ):
        return
    raise RuntimeOwnershipLostError(f"agent {agent_id} no longer owns its runtime row")


type LegacyClaims = Literal["completed", "aborted"]


async def close_admitted_native_inbounds(
    conn: AsyncConnectionLike,
    incarnation: RuntimeIncarnation,
    result: Literal["target_gone", "fenced"],
    legacy_claims: LegacyClaims | None,
) -> None:
    lease = incarnation.write_lease
    if lease is not None and lease.harness == "meiva":
        _ = await conn.execute(CLOSE_NATIVE_FOREGROUND_STOPS, (result, incarnation.agent_id))
    elif lease is None and legacy_claims is not None:
        unknown = legacy_claims == "aborted"
        _ = await conn.execute(
            CONSUME_LEGACY_NATIVE_CLAIMS, (unknown, incarnation.agent_id, unknown)
        )


_UNSENT_RESTART_CONTINUATIONS: LiteralString = (
    "m.agent_id=%s AND m.kind='system_note' AND m.payload->>'note_tag'=%s "
    "AND ((m.status='pending' AND m.claimed_at IS NULL) OR "
    "(m.status='claimed' AND m.payload->%s='true'::jsonb)) "
    "AND (m.payload->'restart_continuation'='true'::jsonb OR "
    "(m.source=%s AND NOT (m.payload ? 'restart_continuation')))"
)


# meiva:link agent/graph/docs/turn-interrupts.md
async def has_unsent_restart_continuation(conn: AsyncConnectionLike, agent_id: int) -> bool:
    cursor = await conn.execute(
        "SELECT 1 FROM inbound_messages m WHERE "  # noqa: S608
        + _UNSENT_RESTART_CONTINUATIONS
        + " AND "
        + not_passive_inbound("m")
        + " LIMIT 1",
        (
            agent_id,
            NoteTag.LIFECYCLE_RESTART.value,
            EXTERNAL_RESERVATION_FIELD,
            HOST_RESTART_SOURCE,
        ),
    )
    return await cursor.fetchone() is not None


# meiva:link agent/graph/docs/turn-interrupts.md
async def queue_restart_note(
    conn: AsyncConnectionLike, agent_id: int, note: ResumeNote, *, continuing_turn: bool
) -> None:
    if continuing_turn:
        _ = await conn.execute(
            "UPDATE inbound_messages m SET status='done', "  # noqa: S608
            "payload=payload || jsonb_build_object('consumed_without_execution',true, "
            "'discard_reason', CASE WHEN source=%s THEN 'superseded_host_restart' "
            "ELSE 'superseded_restart_continuation' END) WHERE " + _UNSENT_RESTART_CONTINUATIONS,
            (
                HOST_RESTART_SOURCE,
                agent_id,
                note.note_tag,
                EXTERNAL_RESERVATION_FIELD,
                HOST_RESTART_SOURCE,
            ),
        )
    _ = await conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source,payload) "
        "VALUES(%s,%s,'system_note',%s,jsonb_build_object('note_tag',%s::text, "
        "'restart_continuation',%s::boolean))",
        (agent_id, note.content, note.source, note.note_tag, continuing_turn),
    )
