"""Cold-read candidate filtering and idle hidden-worker pruning for `read_roster_pass`."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import LiveDescendant
from meiva_meta_harness.agent_host.invocation.hosted.rows import Hosted, RosterFlags, Runner


def not_focused(_agent: UUID) -> bool:
    return False


def add_hidden_ancestors(
    selected: set[UUID],
    workers_map: Mapping[UUID, tuple[UUID, ...]],
    born_displayed: Mapping[UUID, bool],
    available: Mapping[UUID, object],
) -> None:
    """Include hidden intermediate ancestors linking every selected hidden Agent upward."""
    pending = list(selected)
    while pending:
        current = pending.pop()
        if born_displayed.get(current, True):
            continue
        for above in workers_map.get(current, ()):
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
) -> bool:
    """Whether `agent.db` must be opened on this roster pass instead of skipping it lazily."""
    if not is_born_hidden or is_focused(agent) or agent in roster_flags or agent in keep_hidden:
        return True
    found = hosted.get(agent)
    if found is not None and found.runner is not Runner.HOST:
        return True
    if running_turn_id(agent) is not None or shells.get(agent, 0) > 0:
        return True
    return version is not None and heard_from is not None and version != heard_from


def select_cold_candidates(
    agents_seq: Sequence[UUID],
    *,
    above_map: Mapping[UUID, tuple[UUID, ...]],
    born_displayed: Mapping[UUID, bool],
    local_harnesses: Mapping[UUID, Harness],
    hosted: Mapping[UUID, Hosted],
    roster_flags: Mapping[UUID, RosterFlags],
    shells: Mapping[UUID, int],
    running_turn_id: Callable[[UUID], str | None],
    is_focused: Callable[[UUID], bool],
    versions: Sequence[int | None],
    heard_from: int | None,
    keep_hidden: Collection[UUID] = (),
) -> tuple[list[UUID], list[UUID]]:
    """Split `agents_seq` into `(must_open, skipped_host)` for cold `read_roster_pass`."""
    wanted = {
        agent
        for agent, version in zip(agents_seq, versions, strict=True)
        if needs_cold_record(
            agent,
            is_born_hidden=not born_displayed.get(agent, True),
            hosted=hosted,
            roster_flags=roster_flags,
            shells=shells,
            running_turn_id=running_turn_id,
            is_focused=is_focused,
            version=version,
            heard_from=heard_from,
            keep_hidden=keep_hidden,
        )
    }
    add_hidden_ancestors(wanted, above_map, born_displayed, hosted)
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
