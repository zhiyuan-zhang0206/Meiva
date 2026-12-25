"""Warm-cache snapshots and validity matching for single-pass `UserActivity` roster reads."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from uuid import UUID

from base.api_contracts.conversation.live_chat import LiveHostModel, LiveOperations, LiveUserAgent
from base.lm.harness import ContextUsage
from base.lm.harness.session import BackgroundItem
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_record import (
    AgentRecord,
)

from .models import (
    PreparedRoster,
    RosterPassData,
    VisibleDynamicSnapshot,
    WarmRosterPass,
    WorkerDynamicSnapshot,
    WorkerIdentity,
)


def live_running_turns(
    agents: Sequence[UUID], running_turn_id: Callable[[UUID], str | None]
) -> dict[UUID, str]:
    running: dict[UUID, str] = {}
    for agent in agents:
        turn = running_turn_id(agent)
        if turn is not None:
            running[agent] = turn
    return running


def visible_dynamic_snapshot(
    rows: Sequence[LiveUserAgent],
    records: Mapping[UUID, AgentRecord],
    *,
    context_usage: Callable[[UUID], ContextUsage | None] | None,
    models: Mapping[UUID, LiveHostModel],
    has_bridge_binding: Callable[[UUID], bool] | None,
) -> VisibleDynamicSnapshot:
    return tuple(
        (
            row.agent,
            None if context_usage is None else context_usage(row.agent),
            models.get(row.agent),
            (
                None
                if has_bridge_binding is None or records[row.agent].attached is None
                else has_bridge_binding(row.agent)
            ),
        )
        for row in rows
    )


def active_worker_dynamic_snapshot(
    prepared: PreparedRoster,
    *,
    workers: Mapping[UUID, WorkerIdentity],
    has_bridge_binding: Callable[[UUID], bool] | None,
) -> WorkerDynamicSnapshot:
    ids: set[UUID] = set()
    for found in prepared.workers_by_listed.values():
        ids.update(agent for agent in found if agent in prepared.records)
    ids.update(agent for agent in prepared.remote_identities if agent in prepared.records)
    if not ids:
        return ()
    records = prepared.records
    return tuple(
        (
            agent,
            None if (ident := workers.get(agent)) is None else ident.model,
            (
                None
                if has_bridge_binding is None or records[agent].attached is None
                else has_bridge_binding(agent)
            ),
        )
        for agent in sorted(ids)
    )


def warm_pass_matches(
    warm: WarmRosterPass,
    *,
    seq: int,
    local_tuple: tuple[UUID, ...],
    capabilities: LiveOperations,
    items: Mapping[UUID, tuple[BackgroundItem, ...]],
    running_turn_id: Callable[[UUID], str | None],
    running_shells: Callable[[Iterable[UUID]], Mapping[UUID, int]],
    context_usage: Callable[[UUID], ContextUsage | None] | None,
    models: Mapping[UUID, LiveHostModel],
    workers: Mapping[UUID, WorkerIdentity],
    has_bridge_binding: Callable[[UUID], bool] | None,
) -> bool:
    if (
        seq != warm.seq
        or capabilities != warm.capabilities
        or local_tuple != warm.local_agents
        or dict(items) != warm.items
        or live_running_turns(local_tuple, running_turn_id) != warm.running
        or dict(running_shells(local_tuple)) != warm.shells
    ):
        return False
    current_visible = visible_dynamic_snapshot(
        warm.result.agents,
        warm.result.records,
        context_usage=context_usage,
        models=models,
        has_bridge_binding=has_bridge_binding,
    )
    if current_visible != warm.visible_dynamic:
        return False
    if warm.worker_dynamic:
        records = warm.result.records
        current_workers = tuple(
            (
                agent,
                None if (ident := workers.get(agent)) is None else ident.model,
                (
                    None
                    if has_bridge_binding is None or records[agent].attached is None
                    else has_bridge_binding(agent)
                ),
            )
            for agent, _, _ in warm.worker_dynamic
        )
        if current_workers != warm.worker_dynamic:
            return False
    return True


def build_warm_pass(
    *,
    seq: int,
    local_tuple: tuple[UUID, ...],
    schedule_agents: tuple[UUID, ...],
    capabilities: LiveOperations,
    running_turn_id: Callable[[UUID], str | None],
    shells: Mapping[UUID, int],
    items: dict[UUID, tuple[BackgroundItem, ...]],
    agents: Sequence[LiveUserAgent],
    prepared: PreparedRoster,
    context_usage: Callable[[UUID], ContextUsage | None] | None,
    models: Mapping[UUID, LiveHostModel],
    workers: Mapping[UUID, WorkerIdentity],
    has_bridge_binding: Callable[[UUID], bool] | None,
    result: RosterPassData,
) -> WarmRosterPass:
    return WarmRosterPass(
        seq=seq,
        local_agents=local_tuple,
        schedule_agents=schedule_agents,
        capabilities=capabilities,
        running=live_running_turns(local_tuple, running_turn_id),
        shells=dict(shells),
        items=items,
        visible_dynamic=visible_dynamic_snapshot(
            agents,
            prepared.records,
            context_usage=context_usage,
            models=models,
            has_bridge_binding=has_bridge_binding,
        ),
        worker_dynamic=active_worker_dynamic_snapshot(
            prepared, workers=workers, has_bridge_binding=has_bridge_binding
        ),
        result=result,
    )
