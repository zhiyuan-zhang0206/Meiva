from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from psycopg import Connection
from psycopg.rows import dict_row
from pydantic import BaseModel

from base.agents.history.checkpoint_segment import read_native_body_batch
from base.agents.history.runtime_locators import MAX_BODY_BATCH, NativeBodyBatch
from base.agents.history.timeline_item import ResolvedTimelineBody, TimelineItem
from base.agents.messages.quote import RuntimeQuoteEvidence
from base.agents.runtime_events import reader
from base.agents.to_user.delivery.store import delivery_mode
from base.api_contracts.runtime_event import (
    OpaqueId,
    RuntimeBodyState,
    RuntimeEventKind,
    RuntimeEventV2,
    RuntimeTextBody,
    Seq,
)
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
    active_epoch: int
    active_context_id: OpaqueId
    active_turn_id: OpaqueId | None
    phase: str
    older_before_seq: Seq | None
    fence: list[OpaqueId | None]
    fence_after_seq: Seq | None
    reset_window: bool = False
    quote_eligible: list[Seq]
    rendered: dict[Seq, TimelineItem]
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


async def resolve_quote_body(
    request: Request,
    row: reader.EventRow,
    bindings: dict[UUID, reader.RecordBinding],
    mode: UserDeliveryMode,
) -> RuntimeQuoteEvidence:
    resolved = (await resolve_rows(request, [row], bindings, mode)).get(row.seq)
    if resolved is None:
        return RuntimeQuoteEvidence(RuntimeBodyState.REVISION_PENDING)
    item = resolved.item
    if item is None:
        return RuntimeQuoteEvidence(resolved.body_state)
    return RuntimeQuoteEvidence(
        state=resolved.body_state,
        text=item.payload,
        author=(item.source or "User") if item.kind == "inbound_chat" else "Agent",
        created_at=item.created_at,
        running=bool(item.activity_pending),
    )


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


class PageSelector(BaseModel):
    after_seq: Seq | None = None
    through_seq: Seq | None = None
    before_seq: Seq | None = None
    around_seq: Seq | None = None
    fence_after_seq: Seq | None = None
    limit: int = MAX_BODY_BATCH

    def extent(self, floor: int, head: int) -> tuple[int, int, bool]:
        if self.after_seq is not None:
            after = int(self.after_seq)
            if not floor <= after <= head:
                return floor + 1, floor, True
            upper = head if self.through_seq is None else min(head, int(self.through_seq))
            return after + 1, min(upper, after + self.limit), upper < after
        if self.around_seq is not None:
            seq = int(self.around_seq)
            if not floor < seq <= head:
                return floor + 1, floor, True
            first = max(floor + 1, min(seq - self.limit // 2, head - self.limit + 1))
            return first, min(head, first + self.limit - 1), False
        last = head if self.before_seq is None else min(head, int(self.before_seq) - 1)
        last = max(last, floor)
        return max(floor + 1, last - self.limit + 1), last, False


def _snapshot(
    request: Request, agent_id: int, selector: PageSelector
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
        first, last, reset = selector.extent(floor, head)
        rows = (
            []
            if reset or selector.fence_after_seq is not None
            else reader.page(
                conn,
                agent_id,
                stream,
                first=first,
                last=last,
            )
        )
        return (
            _window(conn, agent_id, stream, selector, first, last, rows, reset=reset),
            rows,
            reader.record_bindings(conn, rows),
            mode,
        )


def _window(
    conn: Connection,
    agent_id: int,
    stream: reader.Stream,
    selector: PageSelector,
    first: int,
    last: int,
    rows: list[reader.EventRow],
    *,
    reset: bool,
) -> TimelinePage:
    floor, head = stream.retention_floor, stream.last_seq
    turn, phase = reader.turn_state(conn, agent_id, stream)
    fence = (
        []
        if turn is None
        else reader.turn_fence(
            conn,
            agent_id,
            turn,
            after=int(selector.fence_after_seq or "0"),
            limit=MAX_BODY_BATCH + 1,
        )
    )
    return TimelinePage(
        head_seq=str(head),
        retention_floor=str(floor),
        scanned_through=str(floor if reset else last),
        active_epoch=stream.epoch,
        active_context_id=str(stream.context_id),
        active_turn_id=None if turn is None else str(turn),
        phase=phase,
        older_before_seq=str(first) if first > floor + 1 and first <= last else None,
        fence=[str(block) if block is not None else None for _, block in fence[:MAX_BODY_BATCH]],
        fence_after_seq=str(fence[MAX_BODY_BATCH - 1][0]) if len(fence) > MAX_BODY_BATCH else None,
        reset_window=reset,
        quote_eligible=[str(row.seq) for row in rows if row.quote_eligible],
        rendered={},
        items=[],
    )


_V2_TEXT_ITEM_KINDS: dict[RuntimeEventKind, str] = {
    RuntimeEventKind.PROMPT: "system_prompt",
    RuntimeEventKind.REPLY: "agent_chat",
    RuntimeEventKind.REASONING: "agent_reasoning",
    RuntimeEventKind.TOOL_CALL: "agent_code",
    RuntimeEventKind.TOOL_RESULT: "code_output",
    RuntimeEventKind.COMPACT: "inbound_compact_summary",
}


def needs_rendered_overlay(event: RuntimeEventV2, item: TimelineItem) -> bool:
    if not isinstance(event.body, RuntimeTextBody):
        return True
    if _V2_TEXT_ITEM_KINDS.get(event.kind) != item.kind:
        return True
    extra_fields = (
        item.source,
        item.inbound_id,
        item.browser_send_id,
        item.publication_key,
        item.quote,
        item.activity_pending,
        item.compact_id,
        item.reasoning_ms,
        item.reasoning_tokens,
        item.exec_ms,
        item.code_elapsed_ms,
        item.model_call_ms,
        item.images,
        item.image_dimensions,
        item.files,
        item.image_captions,
        item.sdk_calls,
    )
    if any(value is not None for value in extra_fields):
        return True
    if item.kind == "agent_chat" and not item.user_facing:
        return True
    return event.kind is not RuntimeEventKind.PROMPT and not item.show_timestamp


@router.get("/api/agents/{agent_id}/timeline/v2", dependencies=[Depends(deny_isolated_result_read)])
async def get_runtime_timeline(
    agent_id: int,
    request: Request,
    after_seq: Annotated[Seq | None, Query()] = None,
    through_seq: Annotated[Seq | None, Query()] = None,
    before_seq: Annotated[Seq | None, Query()] = None,
    around_seq: Annotated[Seq | None, Query()] = None,
    fence_after_seq: Annotated[Seq | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_BODY_BATCH)] = MAX_BODY_BATCH,
) -> LegacyTimelineRoute | TimelinePage:
    if sum(
        value is not None for value in (after_seq, before_seq, around_seq, fence_after_seq)
    ) > 1 or (through_seq is not None and after_seq is None):
        raise HTTPException(422, "Timeline selectors are mutually exclusive")
    selector = PageSelector(
        after_seq=after_seq,
        through_seq=through_seq,
        before_seq=before_seq,
        around_seq=around_seq,
        fence_after_seq=fence_after_seq,
        limit=limit,
    )
    snapshot = await asyncio.to_thread(_snapshot, request, agent_id, selector)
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
        event = row.event(body, state=item.body_state if item is not None else None)
        if item is not None and item.item is not None and needs_rendered_overlay(event, item.item):
            window.rendered[str(row.seq)] = item.item.model_copy(
                update={
                    "item_id": event.source_key,
                    "reading_locator": None,
                    "source_message_id": None,
                    "source_inbound_id": None,
                    "source_block_idx": None,
                }
            )
        window.items.append(event)
    return window
