import asyncio
from collections import defaultdict
from collections.abc import Sequence
from uuid import UUID

from fastapi import HTTPException, Request

from base.agents.history.timeline_item import ResolvedTimelineBody
from base.agents.runtime_events import reader
from base.agents.to_user.delivery.reference import StoredPublication, read_publications
from base.api_contracts.user_delivery import UserDeliveryMode, UserMessage
from gateway.agents.history.runtime_timeline import resolve_rows
from gateway.http.config import gateway_state

type _EventKey = tuple[int, bytes]
type _ModeGroup = tuple[int, UserDeliveryMode]


def _load_referenced_events(
    request: Request, referenced: Sequence[StoredPublication]
) -> tuple[dict[_EventKey, reader.EventRow], dict[UUID, reader.RecordBinding]]:
    keys_by_agent: dict[int, list[bytes]] = defaultdict(list)
    for row in referenced:
        if row.runtime_source_key is not None:
            keys_by_agent[row.agent_id].append(row.runtime_source_key)
    events_by_key: dict[_EventKey, reader.EventRow] = {}
    with gateway_state(request).db_pool.connection() as conn:
        _ = conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        for agent_id, keys in keys_by_agent.items():
            for source_key, event in reader.publication_events(conn, agent_id, keys).items():
                events_by_key[(agent_id, source_key)] = event
        bindings = (
            reader.record_bindings(conn, list(events_by_key.values())) if events_by_key else {}
        )
    return events_by_key, bindings


def _group_events_by_mode(
    referenced: Sequence[StoredPublication],
    events_by_key: dict[_EventKey, reader.EventRow],
    *,
    require_body: bool,
) -> dict[_ModeGroup, list[reader.EventRow]]:
    events_by_group: dict[_ModeGroup, list[reader.EventRow]] = defaultdict(list)
    seen_by_group: dict[_ModeGroup, set[int]] = defaultdict(set)
    for row in referenced:
        key = row.runtime_source_key
        if key is None:
            continue
        event = events_by_key.get((row.agent_id, key))
        if event is None:
            if require_body:
                raise HTTPException(503, "Publication source is temporarily unavailable")
            continue
        group_key = (row.agent_id, row.mode)
        if event.seq not in seen_by_group[group_key]:
            seen_by_group[group_key].add(event.seq)
            events_by_group[group_key].append(event)
    return events_by_group


def _hydrate_row(
    row: StoredPublication,
    events_by_key: dict[_EventKey, reader.EventRow],
    resolved_by_group: dict[_ModeGroup, dict[int, ResolvedTimelineBody]],
    *,
    require_body: bool,
) -> UserMessage | None:
    key = row.runtime_source_key
    if key is None:
        return row.with_content(row.content)
    event = events_by_key.get((row.agent_id, key))
    resolved = (
        resolved_by_group.get((row.agent_id, row.mode), {}).get(event.seq)
        if event is not None
        else None
    )
    if resolved is not None and resolved.item is not None:
        item = resolved.item
        if item.kind == "agent_chat" and item.user_facing:
            return row.with_content(item.payload)
    if require_body:
        raise HTTPException(503, "Publication source is temporarily unavailable")
    return None


async def publication_bodies(
    request: Request, rows: Sequence[StoredPublication], *, require_body: bool = True
) -> list[UserMessage | None]:
    if not rows:
        return []
    referenced = [row for row in rows if row.runtime_source_key is not None]
    if not referenced:
        return [row.with_content(row.content) for row in rows]

    events_by_key, bindings = await asyncio.to_thread(_load_referenced_events, request, referenced)
    events_by_group = _group_events_by_mode(referenced, events_by_key, require_body=require_body)
    resolved_by_group = {
        group_key: await resolve_rows(request, group_events, bindings, group_key[1])
        for group_key, group_events in events_by_group.items()
    }
    return [
        _hydrate_row(row, events_by_key, resolved_by_group, require_body=require_body)
        for row in rows
    ]


async def publication_body(
    request: Request, row: StoredPublication, *, require_body: bool = True
) -> UserMessage | None:
    return (await publication_bodies(request, [row], require_body=require_body))[0]


async def latest_publications(
    request: Request, agent_id: int
) -> list[tuple[StoredPublication, str | None]]:
    def read() -> list[StoredPublication]:
        with gateway_state(request).db_pool.connection() as conn:
            return read_publications(conn, agent_id, newest=True, limit=5)

    rows = await asyncio.to_thread(read)
    hydrated = await publication_bodies(request, rows, require_body=False)
    return [
        (row, message.content if message is not None else None)
        for row, message in zip(rows, hydrated, strict=True)
    ]
