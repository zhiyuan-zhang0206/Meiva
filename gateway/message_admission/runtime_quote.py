import asyncio
from collections.abc import Awaitable, Callable
from uuid import UUID

from fastapi import HTTPException, Request

from base.agents.history.timeline_item import ResolvedTimelineBody
from base.agents.messages.quote import Quote, QuoteV2
from base.agents.runtime_events import reader
from base.agents.runtime_events.model import key_bytes
from base.agents.to_user.delivery.store import delivery_mode
from base.api_contracts.runtime_event import RuntimeBodyState
from base.api_contracts.user_delivery import UserDeliveryMode
from gateway.http.config import GatewayAppState, gateway_config, gateway_state, state_as

type ResolveRuntimeRows = Callable[
    [Request, list[reader.EventRow], dict[UUID, reader.RecordBinding], UserDeliveryMode],
    Awaitable[dict[int, ResolvedTimelineBody]],
]


class RuntimeQuoteAppState(GatewayAppState):
    resolve_runtime_rows: ResolveRuntimeRows


def _quote_snapshot(
    request: Request, agent: int, quote: QuoteV2
) -> tuple[reader.EventRow, dict[UUID, reader.RecordBinding], UserDeliveryMode]:
    with gateway_state(request).db_pool.connection() as conn:
        _ = conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        row = reader.quote_event(
            conn, agent, key_bytes(quote.source_key), int(quote.seq) if quote.seq else None
        )
        if row is None:
            raise HTTPException(422, "Quote source is outside the current conversation scope")
        mode = delivery_mode(conn, agent, gateway_config(request).user_delivery_mode)
        return row, reader.record_bindings(conn, [row]), mode


async def resolve_runtime_quote(request: Request, agent: int, quote: QuoteV2) -> Quote:
    row, bindings, mode = await asyncio.to_thread(_quote_snapshot, request, agent, quote)
    resolved = await state_as(request, RuntimeQuoteAppState).resolve_runtime_rows(
        request, [row], bindings, mode
    )
    body = resolved.get(row.seq)
    if body is not None and body.body_state in {
        RuntimeBodyState.EXPIRED,
        RuntimeBodyState.WITHDRAWN,
    }:
        raise HTTPException(410, "Quote source has been withdrawn")
    if body is None or body.item is None:
        raise HTTPException(503, "Quote source is temporarily unavailable")
    item = body.item
    if item.activity_pending or " ".join(quote.selection.split()) not in " ".join(
        item.payload.split()
    ):
        raise HTTPException(422, "Selected text does not match an eligible source")
    return Quote(
        source_agent_id=agent,
        source_item_id=quote.source_key,
        source_seq=str(row.seq),
        author=(item.source or "User") if item.kind == "inbound_chat" else "Agent",
        created_at=item.created_at,
        text=quote.selection,
    )
