from collections.abc import Iterable
from uuid import UUID

import psycopg
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from agent.runtime.native.checkpoint import PublishTimeline, StageTimeline


async def build_checkpointer(
    pool: AsyncConnectionPool[psycopg.AsyncConnection],
    plugin_state_classes: Iterable[type[BaseModel]] = (),
    *,
    checkpoint_interval: int,
    expected_owner: UUID | None = None,
    machine: str | None = None,
    blob_cache_max_bytes: int | None = None,
    stage_timeline: StageTimeline | None = None,
    publish_timeline: PublishTimeline | None = None,
) -> AsyncPostgresSaver:
    """Build the host saver over the workload pool after Gateway migrates the schema."""
    from agent.runtime.native.checkpoint import PooledPostgresSaver
    from agent.startup import (
        wrap_saver_writes_with_loud_failure,
        wrap_saver_writes_with_nstep_interval,
    )
    from agent.state import build_checkpoint_serde
    from base.agents.history.delta_read_compat import wrap_saver_reads_with_delta_reconstruction

    checkpointer = PooledPostgresSaver.from_pool(
        pool,
        serde=build_checkpoint_serde(plugin_state_classes),
        expected_owner=expected_owner,
        machine=machine,
        blob_cache_max_bytes=blob_cache_max_bytes,
        stage_timeline=stage_timeline,
        publish_timeline=publish_timeline,
    )
    wrap_saver_writes_with_loud_failure(checkpointer)
    wrap_saver_writes_with_nstep_interval(
        checkpointer, checkpoint_interval, verify_coalesced_write=checkpointer.verify_incarnation
    )
    # meiva:link services/docs/agent_runner_side/checkpoint-writes.md
    wrap_saver_reads_with_delta_reconstruction(checkpointer)
    return checkpointer
