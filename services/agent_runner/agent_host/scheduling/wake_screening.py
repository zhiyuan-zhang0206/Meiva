# meiva:note
# Screen a wake for a turn: the agent's stored row, and whether this host runs it.
# Read once per turn, before admission (`AgentHost._run_turn`): the row carries the
# machine, status, harness and two config maps the turn needs, and the quiet
# rejections decide whether this host is the one to run it. Split out of `host.py`
# to keep it inside the file-size ceiling.
# meiva:link base/agents/docs/harness/harness.md

from __future__ import annotations

from collections.abc import Collection

import psycopg
from psycopg_pool import AsyncConnectionPool

from base.agents.birth.harness import LAUNCHABLE_HARNESSES
from base.api_contracts.agent_contract import Harness
from base.db.rows import aquery_one
from base.log import logger
from services.agent_runner.agent_host.scheduling.stored_config import StoredConfig

__all__ = ["is_runnable", "read_stored_config"]


# meiva:note
# Whether the host at `machine` should hand `agent_id` a turn right now. The
# rejections stay quiet rather than WARNING: a foreign agent's wake is normal
# cross-talk (the dispatcher's pattern subscription is cluster-wide, so every
# runner sees every wake). A row configured with an unavailable harness has no
# launcher on this host.
# meiva:link base/agents/docs/harness/harness.md
def is_runnable(
    machine: str,
    agent_id: int,
    stored: StoredConfig,
    *,
    launchable: Collection[Harness] = LAUNCHABLE_HARNESSES,
) -> bool:
    if stored.machine != machine:
        logger.debug(
            "hosted wake for agent {agent_id} belongs to machine {owner} — not ours",
            agent_id=agent_id,
            owner=stored.machine,
        )
        return False
    # meiva:note
    # Every hosted turn enters through here, and the launch op is only one way
    # into a turn: the delivery watchdog, the durable pending scan and pub/sub
    # wakes reach it without one. Without a launcher the only loop this host
    # could run for a row is the built-in one, which is not what the row says.
    # meiva:link base/agents/docs/harness/harness.md
    try:
        harness = Harness(stored.harness)
    except ValueError:
        harness = None
    if harness is None or harness not in launchable:
        logger.debug(
            "hosted wake for agent {agent_id} ignored — harness {harness} has no launcher",
            agent_id=agent_id,
            harness=stored.harness,
        )
        return False
    return True


# meiva:note
# One round trip over the row a turn needs: where it lives (machine), whether it
# may run (status), which runtime loop it was born on (harness) and the two config
# maps that decide what running means. None = the row is gone, a real anomaly (a
# wake was published for an agent that does not exist), and is logged rather than
# screened like the rejections above.
# meiva:link base/agents/docs/harness/harness.md
async def read_stored_config(
    control_pool: AsyncConnectionPool[psycopg.AsyncConnection], agent_id: int
) -> StoredConfig | None:
    async with control_pool.connection() as conn:
        row = await aquery_one(
            conn,
            StoredConfig,
            "WITH stored AS ("
            " SELECT m.id, m.machine, m.status, m.harness, m.config_overlay, m.birth_config,"
            " m.fork_source_agent_id, m.fork_source_checkpoint_id, to_jsonb(m) AS raw_row"
            " FROM agents_meta m WHERE m.id = %s"
            ") "
            "SELECT m.machine, m.status, m.harness, m.config_overlay, m.birth_config, "
            "CASE WHEN m.fork_source_agent_id IS NOT NULL "
            " AND m.raw_row->>'fork_source_kind' = 'external' THEN "
            " CASE WHEN m.raw_row->>'fork_source_harness' = m.harness"
            "  THEN m.fork_source_agent_id END "
            "WHEN birth.harness IS NOT NULL THEN CASE "
            " WHEN birth.harness = m.harness THEN m.fork_source_agent_id END "
            "ELSE (SELECT s.id FROM agents_meta s "
            " WHERE s.id = m.fork_source_agent_id AND s.harness = m.harness) "
            "END AS fork_source_agent_id, "
            "CASE WHEN m.fork_source_agent_id IS NOT NULL "
            " AND m.raw_row->>'fork_source_harness' = m.harness "
            " THEN (m.raw_row->>'fork_clone_op_id')::uuid END AS fork_clone_op_id, "
            "CASE WHEN m.fork_source_agent_id IS NOT NULL "
            " THEN m.raw_row->>'fork_source_locator' END AS fork_source_locator, "
            "CASE WHEN m.fork_source_agent_id IS NOT NULL "
            " THEN m.raw_row->>'fork_source_machine' END AS fork_source_machine, "
            "m.fork_source_checkpoint_id AS fork_source_checkpoint_id, "
            "COALESCE((m.raw_row->>'display_to_user')::boolean, TRUE) AS display_to_user "
            "FROM stored m LEFT JOIN agent_harness_epochs birth "
            " ON birth.agent_id = m.id AND birth.seq = 0",
            (agent_id,),
        )
    if row is None:
        logger.warning(
            "hosted wake for agent {agent_id} has no agents_meta row — ignoring",
            agent_id=agent_id,
        )
        return None
    return row
