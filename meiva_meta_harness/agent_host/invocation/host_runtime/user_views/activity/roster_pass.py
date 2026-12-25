"""Single-pass roster preparation, schedule hydration, and row completion helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping, Sequence
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import (
    LiveDescendant,
    LiveHostModel,
    LiveOperations,
    LiveUserAgent,
)
from base.lm.harness import ContextUsage
from base.lm.harness.session import BackgroundItem
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_record import (
    AgentRecord,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Hosted

from .harness_projection import (
    combine_schedules,
    harness_descendants,
    harness_shells,
    has_turn,
)
from .models import (
    LiveScheduleWork,
    PreparedRoster,
    RosterPassData,
    RosterRead,
    WarmRosterPass,
    WorkerIdentity,
)
from .roster_filter import (
    active_worker_entries,
    add_hidden_ancestors,
    children_index_from,
    missing_external_records,
    prune_idle_workers,
    worker_observations,
    workers_below,
    workers_from,
)
from .warm_pass import build_warm_pass

type WithHarnessFn = Callable[
    [
        Mapping[UUID, WorkerIdentity],
        RosterRead,
        Mapping[UUID, tuple[BackgroundItem, ...]],
    ],
    tuple[dict[UUID, LiveDescendant], dict[UUID, tuple[LiveDescendant, ...]]],
]


def read_bridge_bindings(
    has_bridge_binding: Callable[[UUID], bool] | None,
    agents: Iterable[UUID],
    records: Mapping[UUID, AgentRecord],
) -> dict[UUID, bool]:
    """Snapshot bridge binding presence for attached Agents in `agents` (must run off-loop)."""
    if has_bridge_binding is None:
        return {}
    bindings: dict[UUID, bool] = {}
    for agent in agents:
        if (
            agent not in bindings
            and (record := records.get(agent)) is not None
            and record.attached is not None
        ):
            bindings[agent] = has_bridge_binding(agent)
    return bindings


def db_path_list(
    agents_seq: Sequence[UUID], *, state_dir: object, cache: dict[UUID, str]
) -> list[str]:
    if len(cache) > max(len(agents_seq) * 2, 1024):
        cache.clear()
    result: list[str] = []
    for agent in agents_seq:
        path = cache.get(agent)
        if path is None:
            path = f"{state_dir}/{agent}/agent.db"
            cache[agent] = path
        result.append(path)
    return result


def complete_row(
    row: LiveUserAgent,
    items: Mapping[UUID, tuple[BackgroundItem, ...]],
    read: RosterRead,
    workers: Mapping[UUID, WorkerIdentity] | None,
    *,
    own_identity: WorkerIdentity | None,
    with_harness: WithHarnessFn,
    include_schedules: bool,
    include_workers: bool,
    prune_idle: bool = False,
    keep_hidden: frozenset[UUID] = frozenset(),
) -> LiveUserAgent:
    """Add what the Agent's harness and the Agents below it run."""
    harness_items = items.get(row.agent, ())
    if include_schedules:
        schedules = combine_schedules(row.active_schedules, harness_items)
        row = row.model_copy(update={"active_schedules": schedules})
    if not include_workers:
        return row
    built_shells = harness_shells(harness_items, harness=row.harness)
    combined_shells = (*(row.shells or ()), *built_shells)
    own_descendants = harness_descendants(harness_items, harness=row.harness, node=row.node)
    identities = dict(workers or {})
    if own_identity is not None:
        identities[row.agent] = own_identity
    below, harness = with_harness(identities, read, items)
    own_worker = below.pop(row.agent, None)
    # The row carries its own harness's descendants itself.
    _ = harness.pop(row.agent, None)
    if prune_idle:
        below, harness = prune_idle_workers(
            below,
            harness,
            {agent: item.above for agent, item in identities.items()},
            keep_hidden=keep_hidden,
        )
    return row.model_copy(
        update={
            "shells": combined_shells or None,
            "active_shells_count": row.active_shells_count + len(built_shells),
            "has_live_background": has_turn(harness_items),
            "descendants": own_descendants or None,
            "worker_observations": worker_observations(below, harness, identities) or None,
            "worker": own_worker,
        }
    )


async def hydrate_schedule_work(
    candidates: Sequence[UUID],
    skipped_host: Sequence[UUID],
    workers_map: Mapping[UUID, WorkerIdentity],
    hosted: Mapping[UUID, Hosted],
    records: dict[UUID, AgentRecord],
    *,
    schedule_work: LiveScheduleWork,
    read_records: Callable[[Sequence[UUID], Mapping[UUID, Hosted]], dict[UUID, AgentRecord]],
) -> dict[UUID, tuple[BackgroundItem, ...]]:
    items = dict(await schedule_work((*candidates, *skipped_host)))
    if not items:
        return items
    late_needed = {agent for agent in skipped_host if items.get(agent)}
    if not late_needed:
        return items
    seeded = set(late_needed)
    add_hidden_ancestors(late_needed, workers_map, hosted)
    late_list = [agent for agent in late_needed if agent not in records]
    if late_list:
        records.update(await asyncio.to_thread(read_records, late_list, hosted))
    if len(late_needed) > len(seeded):
        queried = set(candidates)
        queried.update(skipped_host)
        extra = [agent for agent in late_needed if agent not in queried]
        if extra:
            items.update(await schedule_work(extra))
    return items


def build_prepared_roster(
    local_agents: Sequence[UUID],
    capabilities: LiveOperations,
    hosted: Mapping[UUID, Hosted],
    birth: dict[UUID, UUID],
    nested: dict[UUID, UUID],
    workers_map: Mapping[UUID, WorkerIdentity],
    records: dict[UUID, AgentRecord],
    shells: Mapping[UUID, int],
    *,
    local_harnesses: Mapping[UUID, Harness],
    read_records: Callable[[Sequence[UUID], Mapping[UUID, Hosted]], dict[UUID, AgentRecord]],
    has_bridge_binding: Callable[[UUID], bool] | None,
    project_activity: Callable[
        [UUID, RosterRead, Harness, LiveOperations, Mapping[UUID, WorkerIdentity]],
        LiveUserAgent,
    ],
    select_listed: Callable[
        [Mapping[UUID, AgentRecord], Mapping[UUID, WorkerIdentity]], tuple[UUID, ...]
    ],
    select_roots: Callable[
        [Mapping[UUID, UUID], Mapping[UUID, UUID], Sequence[UUID], Mapping[UUID, Hosted]],
        tuple[UUID, ...],
    ],
) -> PreparedRoster:
    listed = select_listed(records, workers_map)
    run = tuple(agent for agent in listed if agent in local_harnesses)
    local_set = set(local_agents)
    index = children_index_from(
        active_worker_entries(workers_map, records, local_set), include_visible=False
    )
    workers_by_listed, below_listed = workers_from(run, workers_map, index, local_harnesses)
    active_listed = tuple(
        agent
        for agent in run
        if (found := hosted.get(agent)) is not None and found.active and agent in records
    )
    roots = select_roots(birth, nested, active_listed, hosted)
    remote_identities = workers_below(roots, index) if roots else {}
    missing = missing_external_records(below_listed, remote_identities, records, local_set)
    if missing:
        records.update(read_records(missing, hosted))
    binding_ids: list[UUID] = list(active_listed)
    for found in workers_by_listed.values():
        binding_ids.extend(found)
    binding_ids.extend(remote_identities)
    bridge_bindings = read_bridge_bindings(has_bridge_binding, binding_ids, records)
    read = RosterRead(hosted, records, shells, index, bridge_bindings)
    rows = tuple(
        project_activity(agent, read, local_harnesses[agent], capabilities, workers_map)
        for agent in active_listed
    )
    return PreparedRoster(
        hosted,
        birth,
        nested,
        records,
        read,
        rows,
        workers_by_listed,
        remote_identities,
        missing,
    )


def finish_roster_pass(
    prepared: PreparedRoster,
    items: dict[UUID, tuple[BackgroundItem, ...]],
    *,
    complete: Callable[
        [LiveUserAgent, Mapping[UUID, WorkerIdentity] | None],
        LiveUserAgent,
    ],
    with_harness: WithHarnessFn,
    keep_hidden: frozenset[UUID],
    can_cache: bool,
    seq_before: int,
    local_tuple: tuple[UUID, ...],
    schedule_agents: tuple[UUID, ...],
    capabilities: LiveOperations,
    running_turn_id: Callable[[UUID], str | None],
    shells: Mapping[UUID, int],
    context_usage: Callable[[UUID], ContextUsage | None] | None,
    models: Mapping[UUID, LiveHostModel],
    workers: Mapping[UUID, WorkerIdentity],
    store_warm: Callable[[WarmRosterPass], None],
) -> RosterPassData:
    agents = tuple(
        complete(row, prepared.workers_by_listed.get(row.agent)) for row in prepared.rows
    )
    remote_workers, remote_harness = with_harness(prepared.remote_identities, prepared.read, items)
    remote_workers, remote_harness = prune_idle_workers(
        remote_workers,
        remote_harness,
        {agent: item.above for agent, item in prepared.remote_identities.items()},
        keep_hidden=keep_hidden,
    )
    observed = (
        worker_observations(remote_workers, remote_harness, prepared.remote_identities)
        if remote_workers or remote_harness
        else ()
    )
    result = RosterPassData(
        agents, observed, prepared.birth, prepared.nested, prepared.hosted, prepared.records
    )
    if (
        can_cache
        and not prepared.missing_external
        and all(row.liveness != "unavailable" for row in agents)
    ):
        store_warm(
            build_warm_pass(
                seq=seq_before,
                local_tuple=local_tuple,
                schedule_agents=schedule_agents,
                capabilities=capabilities,
                running_turn_id=running_turn_id,
                shells=shells,
                items=items,
                agents=agents,
                prepared=prepared,
                context_usage=context_usage,
                models=models,
                workers=workers,
                result=result,
            )
        )
    return result
