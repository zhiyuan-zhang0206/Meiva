# meiva:note
# Serialize queue mutation with the admitted consumer's runtime authority.
# Foreground stop closure uses the runtime writer lock already held by the release transaction.

from typing import Literal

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
from base.db.protocols import AsyncConnectionLike
from base.deploy.lifecycle.host_exit_message import HOST_RESTART_SOURCE
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError


async def lock_inbound_owner(
    conn: AsyncConnectionLike, agent_id: int, *, incarnation: RuntimeIncarnation | None
) -> None:
    if incarnation is not None:
        try:
            _ = await lock_runtime_writer(conn, incarnation.require_agent(agent_id))
        except StaleIncarnationError as exc:
            raise RuntimeOwnershipLostError(
                f"agent {agent_id} no longer owns its runtime row"
            ) from exc
        return
    row = await lock_owner(conn, agent_id)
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


# meiva:link services/agent_runner/agent_host/lifecycle/docs/graceful-exit.md
async def queue_restart_note(
    conn: AsyncConnectionLike, agent_id: int, note: ResumeNote, *, continuing_turn: bool
) -> None:
    if continuing_turn and note.source == HOST_RESTART_SOURCE:
        _ = await conn.execute(
            "UPDATE inbound_messages SET status='done', "
            "payload=payload || jsonb_build_object('consumed_without_execution',true, "
            "'discard_reason','superseded_host_restart') "
            "WHERE agent_id=%s AND kind='system_note' AND source=%s "
            "AND payload->>'note_tag'=%s AND status='pending' AND claimed_at IS NULL",
            (agent_id, note.source, note.note_tag),
        )
    _ = await conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source,payload) "
        "VALUES(%s,%s,'system_note',%s,jsonb_build_object('note_tag',%s::text))",
        (agent_id, note.content, note.source, note.note_tag),
    )
