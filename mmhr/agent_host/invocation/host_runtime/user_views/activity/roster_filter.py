"""Cold-read candidate filtering and idle hidden-worker pruning for `read_roster_pass`."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Protocol
from uuid import UUID

from base.api_contracts.conversation.chat.live_chat import LiveDescendant, WorkerObservation
from base.api_contracts.runtime.agent.agent_contract import Harness
from mmhr.agent_host.invocation.hosted.rows import Hosted, RosterFlags, Runner


class RosterWorkerMeta(Protocol):
    @property
    def above(self) -> tuple[UUID, ...]: ...

    @property
    def born_displayed(self) -> bool: ...


def not_focused(_agent: UUID) -> bool:
    return False


def add_hidden_ancestors(
    selected: set[UUID],
    workers_map: Mapping[UUID, RosterWorkerMeta],
    available: Mapping[UUID, object],
) -> None:
    """Include hidden intermediate ancestors linking every selected hidden Agent upward."""
    pending = list(selected)
    while pending:
        current = pending.pop()
        meta = workers_map.get(current)
        if meta is None or meta.born_displayed:
            continue
        for above in meta.above:
            if above in available and above not in selected:
                selected.add(above)
                pending.append(above)


def needs_cold_record(
    agent: UUID,
    *,
    is_born_hidden: bool,
    hosted: Mapping[UUID, Hosted],
    roster_flags: Mapping[UUID, RosterFlags],
    shells: Mapping[UUID, int],
    running_turn_id: Callable[[UUID], str | None],
    is_focused: Callable[[UUID], bool],
    version: int | None,
    heard_from: int | None,
    keep_hidden: Collection[UUID] = (),
    has_running_schedule: Callable[[UUID], bool] | None = None,
) -> bool:
    """Whether `agent.db` must be opened on this roster pass instead of skipping it lazily."""
    if not is_born_hidden or is_focused(agent) or agent in roster_flags or agent in keep_hidden:
        return True
    found = hosted.get(agent)
    if found is not None and found.runner is not Runner.HOST:
        return True
    if (
        running_turn_id(agent) is not None
        or shells.get(agent, 0) > 0
        or (has_running_schedule is not None and has_running_schedule(agent))
    ):
        return True
    return version is not None and heard_from is not None and version != heard_from


def select_cold_candidates(
    agents_seq: Sequence[UUID],
    *,
    workers: Mapping[UUID, RosterWorkerMeta],
    local_harnesses: Mapping[UUID, Harness],
    hosted: Mapping[UUID, Hosted],
    roster_flags: Mapping[UUID, RosterFlags],
    shells: Mapping[UUID, int],
    running_turn_id: Callable[[UUID], str | None],
    is_focused: Callable[[UUID], bool],
    versions: Sequence[int | None],
    heard_from: int | None,
    keep_hidden: Collection[UUID] = (),
    has_running_schedule: Callable[[UUID], bool] | None = None,
) -> tuple[list[UUID], list[UUID]]:
    """Split `agents_seq` into `(must_open, skipped_host)` for cold `read_roster_pass`."""
    wanted = {
        agent
        for agent, version in zip(agents_seq, versions, strict=True)
        if needs_cold_record(
            agent,
            is_born_hidden=(meta := workers.get(agent)) is not None and not meta.born_displayed,
            hosted=hosted,
            roster_flags=roster_flags,
            shells=shells,
            running_turn_id=running_turn_id,
            is_focused=is_focused,
            version=version,
            heard_from=heard_from,
            keep_hidden=keep_hidden,
            has_running_schedule=has_running_schedule,
        )
    }
    add_hidden_ancestors(wanted, workers, hosted)
    selected = [agent for agent in agents_seq if agent in wanted]
    skipped_host = [
        agent
        for agent in agents_seq
        if agent not in wanted
        and agent in local_harnesses
        and (found := hosted.get(agent)) is not None
        and found.active
        and found.runner is Runner.HOST
    ]
    return selected, skipped_host


def _is_active_harness(item: LiveDescendant) -> bool:
    return bool(
        item.active
        or item.working
        or item.active_shells_count > 0
        or item.active_schedules_count > 0
        or item.has_live_background
    )


def _harness_keep_ids(
    listed: tuple[LiveDescendant, ...], by_id: Mapping[str, LiveDescendant]
) -> set[str]:
    pending = [item for item in listed if _is_active_harness(item)]
    keep = {item.external_id for item in pending if item.external_id is not None}
    while pending:
        parent_id = pending.pop().parent_id
        parent = None if parent_id is None else by_id.get(parent_id)
        if parent_id is not None and parent is not None and parent_id not in keep:
            keep.add(parent_id)
            pending.append(parent)
    return keep


def active_harness_closure(listed: tuple[LiveDescendant, ...]) -> tuple[LiveDescendant, ...]:
    """Keep active harness descendants and any intermediate harness ancestors linking them."""
    by_id = {item.external_id: item for item in listed if item.external_id is not None}
    keep = _harness_keep_ids(listed, by_id)
    return tuple(item for item in listed if item.external_id is None or item.external_id in keep)


def _kept_workers(
    seeds: set[UUID],
    below: Mapping[UUID, object],
    above_map: Mapping[UUID, tuple[UUID, ...]],
) -> set[UUID]:
    keep = set(seeds)
    pending = list(seeds)
    while pending:
        for above in above_map.get(pending.pop(), ()):
            if above in below and above not in keep:
                keep.add(above)
                pending.append(above)
    return keep


def prune_idle_workers(
    below: Mapping[UUID, LiveDescendant],
    harness: Mapping[UUID, tuple[LiveDescendant, ...]],
    above_map: Mapping[UUID, tuple[UUID, ...]],
    *,
    keep_hidden: Collection[UUID] = (),
) -> tuple[dict[UUID, LiveDescendant], dict[UUID, tuple[LiveDescendant, ...]]]:
    """Keep active hidden workers, active harness descendants, and their hidden ancestor chains."""
    active_harness = {
        owner: kept for owner, listed in harness.items() if (kept := active_harness_closure(listed))
    }
    seeds = {
        agent
        for agent, worker in below.items()
        if worker.active or agent in active_harness or agent in keep_hidden
    }
    keep = _kept_workers(seeds, below, above_map)
    return (
        {agent: worker for agent, worker in below.items() if agent in keep},
        {
            owner: items
            for owner, items in active_harness.items()
            if owner in keep or owner not in below
        },
    )


def active_worker_entries[W: RosterWorkerMeta](
    workers_map: Mapping[UUID, W],
    records: Mapping[UUID, object],
    local_set: set[UUID],
) -> list[tuple[UUID, W]]:
    """Keep only workers with records or absent from `local_set`, skipping idle hidden HOST rows."""
    return [
        (agent, identity)
        for agent, identity in workers_map.items()
        if agent in records or agent not in local_set
    ]


def missing_external_records(
    below_listed: Mapping[UUID, object],
    remote_identities: Mapping[UUID, object],
    records: Mapping[UUID, object],
    local_set: set[UUID],
) -> tuple[UUID, ...]:
    return tuple(
        dict.fromkeys(
            agent
            for agent in (*below_listed, *remote_identities)
            if agent not in records and agent not in local_set
        )
    )


def children_index_from[W: RosterWorkerMeta](
    entries: Sequence[tuple[UUID, W]], *, include_visible: bool
) -> Mapping[UUID, Mapping[UUID, W]]:
    children: defaultdict[UUID, dict[UUID, W]] = defaultdict(dict)
    for agent, identity in entries:
        if include_visible or not identity.born_displayed:
            for above in identity.above:
                children[above][agent] = identity
    return children


def workers_below[W: RosterWorkerMeta](
    roots: tuple[UUID, ...], children: Mapping[UUID, Mapping[UUID, W]]
) -> dict[UUID, W]:
    found: dict[UUID, W] = {}
    visited = set(roots)
    pending = list(roots)
    while pending:
        for agent, identity in children.get(pending.pop(), {}).items():
            if agent not in visited:
                found[agent] = identity
                visited.add(agent)
                pending.append(agent)
    return found


def workers_from[W: RosterWorkerMeta](
    run: Sequence[UUID],
    workers_map: Mapping[UUID, W],
    index: Mapping[UUID, Mapping[UUID, W]],
    agents: Mapping[UUID, Harness],
) -> tuple[dict[UUID, dict[UUID, W]], dict[UUID, W]]:
    workers = {agent: workers_below((agent,), index) for agent in run}
    below = {
        one: identity
        for found in workers.values()
        for one, identity in found.items()
        if one in agents
    }
    # A worker's own row entry is built from its identity, also when nothing is above it here.
    below |= {agent: identity for agent in run if (identity := workers_map.get(agent)) is not None}
    return workers, below


def worker_observations(
    workers: Mapping[UUID, LiveDescendant],
    harness: Mapping[UUID, tuple[LiveDescendant, ...]],
    identities: Mapping[UUID, RosterWorkerMeta],
) -> tuple[WorkerObservation, ...]:
    """Attach each worker under its birth parent and each harness descendant under its owner."""
    return (
        *(
            WorkerObservation(parent=identities[agent].above[0], worker=worker)
            for agent, worker in workers.items()
        ),
        *(
            WorkerObservation(parent=agent, worker=below)
            for agent, listed in harness.items()
            for below in listed
        ),
    )
