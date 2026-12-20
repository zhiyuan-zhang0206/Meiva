from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from base.api_contracts.host.agent_roster import (
    DEFAULT_DIRECTORY_LIMIT,
    AgentDirectoryPage,
    AgentDirectoryQuery,
    AgentDirectoryRow,
    RosterAgent,
)

from ..config import ManagedBirthFacts


@dataclass(frozen=True, slots=True)
class DirectoryLabels:
    read: Callable[[Sequence[UUID]], Mapping[UUID, str | None]]
    configured_display: Callable[[], Mapping[UUID, bool]]


def _directory_match(row: AgentDirectoryRow, query: str, before_alias: int | None) -> bool:
    if before_alias is not None and (row.alias is None or row.alias >= before_alias):
        return False
    return not query or query in (row.uuid, str(row.alias)) or query in (row.label or "").lower()


def collect_agents_page(
    *,
    peers: tuple[RosterAgent, ...],
    unavailable_hosts: tuple[str, ...],
    provider_roster: Collection[UUID],
    managed_births: Mapping[UUID, ManagedBirthFacts],
    cluster_alias_for: Callable[[UUID], int | None],
    labels: Callable[[Sequence[UUID]], Mapping[UUID, str | None]],
    configured_display: Mapping[UUID, bool],
    query: AgentDirectoryQuery,
) -> AgentDirectoryPage[int]:
    shown = labels(tuple(provider_roster))
    roster = {
        str(uid): (
            AgentDirectoryRow(uuid=str(uid), alias=cluster_alias_for(uid), label=shown[uid]),
            managed_births[uid].display_to_user
            if uid in managed_births
            else configured_display.get(uid, True),
        )
        for uid in provider_roster
    }
    conflicts: set[str] = set()
    for peer in peers:
        uid = str(peer.agent)
        if uid in roster:
            conflicts.add(uid)
        roster[uid] = (
            AgentDirectoryRow(uuid=uid, alias=peer.alias, label=peer.label),
            peer.display_to_user,
        )
    for uid in conflicts:
        del roster[uid]
    needle = (query.query or "").strip().lower()
    display_to_user = query.display_to_user
    limit = DEFAULT_DIRECTORY_LIMIT if query.limit is None else query.limit
    rows = [
        row
        for row, visible in roster.values()
        if (display_to_user is None or visible is display_to_user)
        and _directory_match(row, needle, query.before_alias)
    ]
    rows.sort(key=lambda row: (row.alias or 0, row.uuid), reverse=True)
    page = tuple(rows[:limit])
    next_cursor = page[-1].alias if len(rows) > limit else None
    return AgentDirectoryPage[int](
        agents=page, next_cursor=next_cursor, total=len(rows), unavailable_hosts=unavailable_hosts
    )
