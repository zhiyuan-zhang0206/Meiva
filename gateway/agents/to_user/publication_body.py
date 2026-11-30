import asyncio
from uuid import UUID

from fastapi import HTTPException, Request

from base.agents.runtime_events import reader
from base.agents.to_user.delivery.reference import StoredPublication, read_publications
from base.api_contracts.user_delivery import UserMessage
from gateway.agents.history.runtime_timeline import resolve_rows
from gateway.http.config import gateway_state


async def publication_body(
    request: Request, row: StoredPublication, *, require_body: bool = True
) -> UserMessage | None:
    key = row.runtime_source_key
    if key is None:
        return row.with_content(row.content)

    def load() -> tuple[reader.EventRow, dict[UUID, reader.RecordBinding]] | None:
        with gateway_state(request).db_pool.connection() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            event = reader.publication_event(conn, row.agent_id, key)
            if event is None:
                return None
            return event, reader.record_bindings(conn, [event])

    located = await asyncio.to_thread(load)
    if located is not None:
        event, bindings = located
        bodies = await resolve_rows(request, [event], bindings, row.mode)
        resolved = bodies.get(event.seq)
        if resolved is not None and resolved.item is not None:
            item = resolved.item
            if (
                item.kind == "agent_chat"
                and item.user_facing
                and (event.checkpoint_id is not None or item.publication_key == row.source_key)
            ):
                return row.with_content(item.payload)
    if require_body:
        raise HTTPException(503, "Publication source is temporarily unavailable")
    return None


async def latest_publications(request: Request, agent_id: int) -> list[UserMessage]:
    def read() -> list[StoredPublication]:
        with gateway_state(request).db_pool.connection() as conn:
            return read_publications(conn, agent_id, newest=True, limit=5)

    result: list[UserMessage] = []
    for row in await asyncio.to_thread(read):
        hydrated = await publication_body(request, row, require_body=False)
        if hydrated is not None:
            result.append(hydrated)
    return result
