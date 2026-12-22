from collections.abc import Callable, Collection
from uuid import UUID

from base.api_contracts.host.agent_roster import (
    DEFAULT_DIRECTORY_LIMIT,
    AgentDirectoryPage,
    AgentDirectoryQuery,
    AgentDirectoryRow,
    DirectoryPosition,
    RosterAgent,
    decode_directory_cursor,
    directory_position,
    encode_directory_cursor,
)

from ..user_views.agent_label import ReadRosterFacts

type _Entry = tuple[AgentDirectoryRow, bool, DirectoryPosition]


def _matches(entry: _Entry, query: AgentDirectoryQuery, before: DirectoryPosition | None) -> bool:
    row, shown, position = entry
    if query.display_to_user is not None and shown is not query.display_to_user:
        return False
    if before is not None and position >= before:
        return False
    needle = (query.query or "").strip().lower()
    return not needle or needle in (row.uuid, str(row.alias)) or needle in (row.label or "").lower()


def _merged(local: dict[str, _Entry], peers: tuple[RosterAgent, ...]) -> list[_Entry]:
    """This host's entries and its peers'. An Agent two hosts claim is left out."""
    roster = dict(local)
    conflicts: set[str] = set()
    for peer in peers:
        uid = str(peer.agent)
        if uid in roster:
            conflicts.add(uid)
        roster[uid] = (
            AgentDirectoryRow(uuid=uid, alias=peer.alias, label=peer.label),
            peer.display_to_user,
            directory_position(peer.agent, peer.last_active_at),
        )
    return [entry for uid, entry in roster.items() if uid not in conflicts]


def collect_agents_page(
    *,
    peers: tuple[RosterAgent, ...],
    unavailable_hosts: tuple[str, ...],
    provider_roster: Collection[UUID],
    cluster_alias_for: Callable[[UUID], int | None],
    facts: ReadRosterFacts,
    query: AgentDirectoryQuery,
) -> AgentDirectoryPage[int]:
    local: dict[str, _Entry] = {
        str(uid): (
            AgentDirectoryRow(uuid=str(uid), alias=cluster_alias_for(uid), label=found.label),
            found.shown,
            directory_position(uid, found.last_active_at),
        )
        for uid, found in facts(tuple(provider_roster)).items()
    }
    limit = DEFAULT_DIRECTORY_LIMIT if query.limit is None else query.limit
    before = None if query.cursor is None else decode_directory_cursor(query.cursor)
    matches = sorted(
        (entry for entry in _merged(local, peers) if _matches(entry, query, before)),
        key=lambda entry: entry[2],
        reverse=True,
    )
    page = matches[:limit]
    next_cursor = encode_directory_cursor(page[-1][2]) if len(matches) > limit else None
    return AgentDirectoryPage[int](
        agents=tuple(row for row, _, _ in page),
        next_cursor=next_cursor,
        total=len(matches),
        unavailable_hosts=unavailable_hosts,
    )
