from __future__ import annotations

import random
from collections.abc import Callable, Iterable
from uuid import UUID

import psycopg
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from agent.execution.parent_facts import ParentFacts
from agent.runtime.native.checkpoint import PublishTimeline, StageTimeline
from agent.runtime.native.session import TurnCheckpoints
from base.agents.runtime_events.timing import ObservationLedger
from base.api_contracts.agent_contract import Harness
from base.clock import Clock
from base.config import ConfigBoot
from base.packages.plugins.extensions import ExtensionRegistry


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


async def build_native_checkpoints(
    pool: AsyncConnectionPool[psycopg.AsyncConnection],
    extensions: Callable[[Harness], ExtensionRegistry],
    *,
    config: ConfigBoot,
    owner: UUID,
    machine: str,
    parent: ParentFacts,
    rng: random.Random,
    clock: Clock,
    observations: ObservationLedger | None = None,
    timeline_hint: PublishTimeline | None = None,
) -> TurnCheckpoints:
    from agent.graph import build_graph  # pyright: ignore[reportUnknownVariableType]
    from agent.turn.hosted import native_runtime_factory
    from services.agent_runner.agent_host.timeline.native import NativeTimelineWriter

    registry = extensions(Harness.MEIVA)
    saver = await build_checkpointer(
        pool,
        [cls for _, cls in registry.state_classes()],
        checkpoint_interval=config.view.agent.checkpoint_interval,
        expected_owner=owner,
        machine=machine,
        blob_cache_max_bytes=config.view.daemon.host_checkpoint_blob_cache_mb * 1024 * 1024,
        stage_timeline=NativeTimelineWriter(
            config.view.agent.user_delivery_mode, clock.now, observations
        ),
        publish_timeline=timeline_hint,
    )
    return native_runtime_factory(saver, build_graph(saver, registry, parent=parent, rng=rng))
