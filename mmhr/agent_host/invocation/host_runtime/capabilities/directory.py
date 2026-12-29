from collections.abc import Callable, Collection
from datetime import UTC
from uuid import UUID

from base.api_contracts.host.agents.agent_roster import (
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

from ..user_views.agent_directory import one_per_key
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
    """This host's entries and its peers'; an Agent two hosts claim is listed once."""
    claims = [
        *local.values(),
        *(
            (
                AgentDirectoryRow(uuid=str(peer.agent), alias=peer.alias, label=peer.label),
                peer.display_to_user,
                directory_position(peer.agent, peer.last_active_at),
            )
            for peer in peers
        ),
    ]
    return one_per_key(
        claims,
        key=lambda entry: entry[0].uuid,
        freshness=lambda entry: entry[2][0].astimezone(UTC).isoformat(timespec="microseconds"),
        content=lambda entry: f"{entry[0].model_dump_json()}{entry[1]}",
        what="Agent",
    )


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
