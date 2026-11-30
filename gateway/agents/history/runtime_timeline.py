from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from psycopg.rows import dict_row
from pydantic import BaseModel

from base.agents.history.checkpoint_segment import read_native_body_batch
from base.agents.history.runtime_locators import MAX_BODY_BATCH, NativeBodyBatch
from base.agents.history.timeline_item import ResolvedTimelineBody
from base.agents.runtime_events import reader
from base.agents.to_user.delivery.store import delivery_mode
from base.api_contracts.runtime_event import RuntimeBodyState, RuntimeEventV2, RuntimeTextBody, Seq
from base.api_contracts.user_delivery import UserDeliveryMode
from gateway.agents.eval_guard import deny_isolated_result_read
from gateway.agents.history.configuration import request_timeline_read
from gateway.agents.history.record_timeline import fetch_record_body_batch
from gateway.http.config import gateway_config, gateway_state
from ops.cluster.rpc import ClusterOpFailed

router = APIRouter()


class LegacyTimelineRoute(BaseModel):
    route: Literal["legacy"] = "legacy"
    legacy_route: str


class TimelinePage(BaseModel):
    route: Literal["v2"] = "v2"
    head_seq: Seq
    retention_floor: Seq
    scanned_through: Seq
    reset_window: bool = False
    items: list[RuntimeEventV2]


async def resolve_rows(
    request: Request,
    rows: list[reader.EventRow],
    bindings: dict[UUID, reader.RecordBinding],
    mode: UserDeliveryMode,
) -> dict[int, ResolvedTimelineBody]:
    groups, native = _body_groups(rows, bindings)
    resolved: dict[int, ResolvedTimelineBody] = {}
    try:
        async with asyncio.timeout(gateway_config(request).timeline_read_timeout_seconds):
            for (agent_id, epoch, checkpoint_id, end), group in native.items():
                batch = NativeBodyBatch(
                    agent_id=agent_id,
                    epoch=epoch,
                    checkpoint_id=checkpoint_id,
                    floor=0,
                    sealed_end=end,
                    locators=tuple(row.native_locator() for row in group),
                )
                bodies = await asyncio.to_thread(_resolve_native, request, batch)
                resolved.update((int(body.seq), body) for body in bodies)
            for key, group in groups.items():
                resolved.update(await _resolve_external(request, bindings[key], group, mode))
    except TimeoutError:
        resolved.update(
            (
                row.seq,
                ResolvedTimelineBody(
                    seq=str(row.seq),
                    source_key=row.event().source_key,
                    body_state=RuntimeBodyState.TIMEOUT,
                ),
            )
            for row in rows
            if row.seq not in resolved
            and (row.binding_id is not None or row.checkpoint_id is not None)
        )
    return resolved


type _NativeBatchKey = tuple[int, int, str, int]


def _body_groups(
    rows: list[reader.EventRow], bindings: dict[UUID, reader.RecordBinding]
) -> tuple[dict[UUID, list[reader.EventRow]], dict[_NativeBatchKey, list[reader.EventRow]]]:
    groups: dict[UUID, list[reader.EventRow]] = defaultdict(list)
    for row in rows:
        if row.binding_id is not None and row.binding_id in bindings:
            groups[row.binding_id].append(row)
    native: dict[_NativeBatchKey, list[reader.EventRow]] = defaultdict(list)
    for row in rows:
        if row.checkpoint_id is not None and row.end_pos is not None:
            native[row.agent_id, row.epoch, row.checkpoint_id, row.end_pos].append(row)
    return groups, native


async def _resolve_external(
    request: Request,
    binding: reader.RecordBinding,
    rows: list[reader.EventRow],
    mode: UserDeliveryMode,
) -> dict[int, ResolvedTimelineBody]:
    try:
        result = await fetch_record_body_batch(
            request, binding.batch(rows), machine=binding.machine, mode=mode
        )
    except (ClusterOpFailed, ValueError):
        return {}
    return {int(body.seq): body for body in result.bodies} if result is not None else {}


def _resolve_native(request: Request, batch: NativeBodyBatch) -> tuple[ResolvedTimelineBody, ...]:
    with (
        gateway_state(request).db.pool(autocommit=True, row_factory=dict_row) as pool,
        pool.connection() as conn,
    ):
        return read_native_body_batch(
            conn,
            batch,
            verify_manifest=reader.native_manifest_visible,
            inputs=request_timeline_read(request).rendering,
        )


def _snapshot(
    request: Request, agent_id: int, after: int | None, limit: int
) -> (
    tuple[TimelinePage, list[reader.EventRow], dict[UUID, reader.RecordBinding], UserDeliveryMode]
    | None
):
    with gateway_state(request).db_pool.connection() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        try:
            mode = delivery_mode(conn, agent_id, gateway_config(request).user_delivery_mode)
        except LookupError as exc:
            raise HTTPException(404, "Agent not found") from exc
        stream = reader.active_stream(conn, agent_id)
        if stream is None:
            return None
        floor, head = stream.retention_floor, stream.last_seq
        first = max(floor + 1, head - limit + 1) if after is None else after + 1
        last = min(head, first + limit - 1)
        reset = after is not None and (after < floor or after > head)
        rows = [] if reset else reader.page(conn, agent_id, stream, first=first, last=last)
        return (
            TimelinePage(
                head_seq=str(head),
                retention_floor=str(floor),
                scanned_through=str(floor if reset else last),
                reset_window=reset,
                items=[],
            ),
            rows,
            reader.record_bindings(conn, rows),
            mode,
        )


@router.get("/api/agents/{agent_id}/timeline/v2", dependencies=[Depends(deny_isolated_result_read)])
async def get_runtime_timeline(
    agent_id: int,
    request: Request,
    after_seq: Annotated[Seq | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_BODY_BATCH)] = MAX_BODY_BATCH,
) -> LegacyTimelineRoute | TimelinePage:
    snapshot = await asyncio.to_thread(
        _snapshot, request, agent_id, None if after_seq is None else int(after_seq), limit
    )
    if snapshot is None:
        return LegacyTimelineRoute(legacy_route=f"/api/agents/{agent_id}/timeline")
    window, rows, bindings, mode = snapshot
    resolved = await resolve_rows(request, rows, bindings, mode)
    for row in rows:
        item = resolved.get(row.seq)
        body = (
            RuntimeTextBody(text=item.item.payload, created_at=item.item.created_at)
            if item is not None and item.item is not None
            else None
        )
        window.items.append(row.event(body, state=item.body_state if item is not None else None))
    return window
