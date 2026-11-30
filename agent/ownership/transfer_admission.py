# meiva:link agent/startup/docs/admission.md

from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from loguru import logger
from psycopg.rows import class_row

from base.agents.incarnation.workspace_generation import (
    lock_workspace_generation_marker,
    read_workspace_generation,
)
from base.db.protocols import AsyncConnectionLike


@dataclass(frozen=True)
class _Placement:
    status: str
    workspace_generation: str | None


@dataclass(frozen=True)
class _Launch:
    harnesses: list[str]


def lock_local_placement(stack: ExitStack, home: Path | None, agent_id: int) -> Path | None:
    if home is None:
        return None
    return stack.enter_context(
        lock_workspace_generation_marker(home=home, agent_id=agent_id, blocking=False)
    )


async def lock_launchable_placement(
    conn: AsyncConnectionLike, agent_id: int, machine: str, marker: Path | None
) -> str | None:
    paused = await conn.execute(
        "SELECT paused_at FROM machines WHERE name = %s FOR SHARE", (machine,)
    )
    machine_row = await paused.fetchone()
    if machine_row is not None and machine_row[0] is not None:
        return None
    async with conn.cursor(row_factory=class_row(_Placement)) as cur:
        _ = await cur.execute(
            "SELECT m.status, to_jsonb(m)->>'workspace_generation' AS workspace_generation "
            "FROM agents_meta m WHERE m.id = %s AND m.machine = %s "
            "FOR UPDATE",
            (agent_id, machine),
        )
        placement = await cur.fetchone()
    if placement is None:
        return None
    relation = await conn.execute("SELECT to_regclass('public.runtime_transfer_results')")
    if (await relation.fetchone()) != (None,):
        reserved = await conn.execute(
            "SELECT 1 FROM runtime_transfer_results WHERE agent_id = %s AND state = 'PREPARED'",
            (agent_id,),
        )
        if await reserved.fetchone() is not None:
            return None
    generation = placement.workspace_generation
    if generation is None:
        return placement.status

    async with conn.cursor(row_factory=class_row(_Launch)) as cur:
        _ = await cur.execute(
            "SELECT r.harnesses FROM runtime_transfer_results r "
            "JOIN agents_meta m ON m.id = r.agent_id "
            "WHERE r.transfer_id = %s AND r.agent_id = %s AND r.to_machine = m.machine "
            "AND r.source_revision + 1 = m.transfer_revision "
            "AND r.state = 'COMMITTED' AND r.ready AND r.launched",
            (generation, agent_id),
        )
        launch = await cur.fetchone()
    try:
        local = read_workspace_generation(marker) if marker is not None else None
    except (OSError, ValueError):
        local = None
    if (
        launch is None
        or local is None
        or not local.matches_ready(generation, harnesses=launch.harnesses)
    ):
        logger.warning(
            "hosted admission refused: transfer {transfer_id} lacks a matching ready workspace and launch",
            agent_id=agent_id,
            transfer_id=generation,
        )
        return None
    return placement.status
