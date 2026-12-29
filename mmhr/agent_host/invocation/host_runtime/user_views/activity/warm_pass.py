"""Warm-cache snapshots and validity matching for single-pass `UserActivity` roster reads."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from uuid import UUID

from base.api_contracts.conversation.chat.live_chat import (
    LiveHostModel,
    LiveOperations,
    LiveUserAgent,
)
from base.lm.harness import ContextUsage
from base.lm.harness.session import BackgroundItem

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


def warm_attached_ids(warm: WarmRosterPass) -> tuple[UUID, ...]:
    """Return attached Agent IDs referenced by `warm` whose bridge binding must be re-checked."""
    records = warm.result.records
    ids: set[UUID] = {
        row.agent for row in warm.result.agents if records[row.agent].attached is not None
    }
    ids.update(agent for agent, _, _ in warm.worker_dynamic if records[agent].attached is not None)
    return tuple(ids)


def visible_dynamic_snapshot(
    rows: Sequence[LiveUserAgent],
    *,
    context_usage: Callable[[UUID], ContextUsage | None] | None,
    models: Mapping[UUID, LiveHostModel],
    bridge_bindings: Mapping[UUID, bool],
) -> VisibleDynamicSnapshot:
    return tuple(
        (
            row.agent,
            None if context_usage is None else context_usage(row.agent),
            models.get(row.agent),
            bridge_bindings.get(row.agent),
        )
        for row in rows
    )


def active_worker_dynamic_snapshot(
    prepared: PreparedRoster,
    *,
    workers: Mapping[UUID, WorkerIdentity],
) -> WorkerDynamicSnapshot:
    ids: set[UUID] = set()
    for found in prepared.workers_by_listed.values():
        ids.update(agent for agent in found if agent in prepared.records)
    ids.update(agent for agent in prepared.remote_identities if agent in prepared.records)
    if not ids:
        return ()
    bridge_bindings = prepared.read.bridge_bindings
    return tuple(
        (
            agent,
            None if (ident := workers.get(agent)) is None else ident.model,
            bridge_bindings.get(agent),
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
    bridge_bindings: Mapping[UUID, bool],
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
        context_usage=context_usage,
        models=models,
        bridge_bindings=bridge_bindings,
    )
    if current_visible != warm.visible_dynamic:
        return False
    if warm.worker_dynamic:
        current_workers = tuple(
            (
                agent,
                None if (ident := workers.get(agent)) is None else ident.model,
                bridge_bindings.get(agent),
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
            context_usage=context_usage,
            models=models,
            bridge_bindings=prepared.read.bridge_bindings,
        ),
        worker_dynamic=active_worker_dynamic_snapshot(prepared, workers=workers),
        result=result,
    )
