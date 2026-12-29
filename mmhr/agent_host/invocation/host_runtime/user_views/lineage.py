"""Who is above whom: the birth record, unless the user nested the Agent under another.

A parent the user set wins over the birth one. Nothing else combines the two: consumers take
the result of `effective_parents`.
"""

from collections.abc import Iterable, Iterator, Mapping
from uuid import UUID

from base.api_contracts.conversation.chat.live_chat import (
    LiveAgentParent,
    LiveUserAgent,
    WorkerObservation,
)


def effective_parents(birth: Mapping[UUID, UUID], nested: Mapping[UUID, UUID]) -> dict[UUID, UUID]:
    """Each Agent's parent. A nesting that lies on a cycle does not count.

    A Host checks only its own Agent when the user nests one, so two nestings can close a
    cycle. The birth record has none, so dropping every nesting on a cycle leaves none.
    """
    manual = {child: parent for child, parent in nested.items() if child != parent}
    while True:
        parents = {**birth, **manual}
        cyclic = [child for child in manual if _on_cycle(child, parents)]
        if not cyclic:
            return parents
        for child in cyclic:
            del manual[child]


def _on_cycle(agent: UUID, parents: Mapping[UUID, UUID]) -> bool:
    seen: set[UUID] = set()
    current = parents.get(agent)
    while current is not None and current not in seen:
        if current == agent:
            return True
        seen.add(current)
        current = parents.get(current)
    return False


def lineage(agents: Iterable[UUID], births: Mapping[UUID, UUID | None]) -> set[UUID]:
    """`agents` and every Agent above them by birth, as far up as `births` says."""
    found = set(agents)
    pending = list(found)
    while pending:
        above = births.get(pending.pop())
        if above is not None and above not in found:
            found.add(above)
            pending.append(above)
    return found


def named_agents(
    rows: Iterable[LiveUserAgent], observations: Iterable[WorkerObservation]
) -> Iterator[UUID]:
    """Every Agent that roster rows and worker observations mention."""
    listed = list(observations)
    for row in rows:
        yield row.agent
        if row.parent is not None:
            yield row.parent.agent
        if row.nested_under is not None:
            yield row.nested_under
        listed.extend(row.worker_observations or ())
        yield from (one.agent for one in row.descendants or () if one.agent is not None)
    for item in listed:
        yield item.parent
        if item.worker.agent is not None:
            yield item.worker.agent


def nest_observations(
    observations: tuple[WorkerObservation, ...],
    parents: Mapping[UUID, UUID],
    nested: Mapping[UUID, UUID],
) -> tuple[WorkerObservation, ...]:
    """The observations, those of nested Agents moved under their effective parent."""
    moved: list[WorkerObservation] = []
    for item in observations:
        agent = item.worker.agent
        if agent is None or agent not in nested:
            moved.append(item)
        elif (parent := parents.get(agent)) is not None:
            moved.append(item.model_copy(update={"parent": parent}))
    return tuple(moved)


def nest_rows(
    rows: Mapping[UUID, LiveUserAgent],
    parents: Mapping[UUID, UUID],
    nested: Mapping[UUID, UUID],
) -> dict[UUID, LiveUserAgent]:
    """The roster rows, those of nested Agents carrying their effective parent."""
    moved: dict[UUID, LiveUserAgent] = {}
    for agent, row in rows.items():
        update: dict[str, object] = {}
        if row.worker_observations is not None:
            update["worker_observations"] = nest_observations(
                row.worker_observations, parents, nested
            )
        if agent in nested:
            parent = parents.get(agent)
            if parent is None:
                update["parent"] = None
            elif row.parent is None or row.parent.agent != parent:
                above = rows.get(parent)
                update["parent"] = LiveAgentParent(
                    agent=parent, alias=None if above is None else above.alias
                )
        moved[agent] = row.model_copy(update=update) if update else row
    return moved
