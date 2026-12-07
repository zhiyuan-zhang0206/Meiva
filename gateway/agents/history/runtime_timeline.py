from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
from contextvars import copy_context  # noqa: TID251
from dataclasses import dataclass
from operator import not_
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from psycopg import Connection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

from base.agents.history.checkpoint_segment import read_native_body_batch
from base.agents.history.runtime_locators import MAX_BODY_BATCH, NativeBodyBatch
from base.agents.history.timeline_item import ResolvedTimelineBody, TimelineItem
from base.agents.history.transcript_timeline.sent import SentRow, row_item
from base.agents.messages.inbound import EXTERNAL_TIMELINE_PICKUP
from base.agents.messages.quote import RuntimeQuoteEvidence
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.runtime_events import reader
from base.agents.runtime_events.live_drafts import read_live_drafts
from base.agents.runtime_events.timing import reply_text_digest
from base.agents.to_user.delivery.store import delivery_mode
from base.api_contracts.idempotency import browser_send_id
from base.api_contracts.runtime_event import (
    ActiveDraftBlock,
    OpaqueId,
    RuntimeAttachmentBody,
    RuntimeBodyState,
    RuntimeCompactBody,
    RuntimeEventBody,
    RuntimeEventKind,
    RuntimeEventV2,
    RuntimeInputBody,
    RuntimeReasoningBody,
    RuntimeReplyBody,
    RuntimeSourceIdentity,
    RuntimeTextBody,
    RuntimeToolCallBody,
    RuntimeToolResultBody,
    Seq,
    Timestamp,
    format_utc_ms,
)
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db import Database
from base.db.rows import query_all
from gateway.agents.eval_guard import deny_isolated_result_read
from gateway.agents.history.configuration import request_timeline_read
from gateway.agents.history.record_timeline import (
    RecordBodyCapability,
    fetch_record_body_batch,
    probe_record_body_capability,
)
from gateway.http.config import (
    GatewayAppState,
    gateway_clock,
    gateway_config,
    gateway_state,
    state_as,
)
from gateway.record_activity import agent_is_running
from ops.cluster.rpc import ClusterOpFailed

router = APIRouter()


_NATIVE_READ_WORKERS = 4
_FENCED_BLOCK_KINDS = frozenset(
    {
        RuntimeEventKind.REPLY,
        RuntimeEventKind.REASONING,
        RuntimeEventKind.TOOL_CALL,
        RuntimeEventKind.TOOL_RESULT,
    }
)


@dataclass(frozen=True)
class NativeTimelineReader:
    pool: ConnectionPool[Connection[DictRow]]
    executor: ThreadPoolExecutor


class NativeTimelineAppState(GatewayAppState):
    native_timeline_reader: NativeTimelineReader


def open_native_timeline_reader(db: Database, releases: AsyncExitStack) -> NativeTimelineReader:
    pool = db.pool(min_size=0, max_size=_NATIVE_READ_WORKERS, autocommit=True, row_factory=dict_row)
    _ = releases.callback(pool.close)
    executor = ThreadPoolExecutor(
        max_workers=_NATIVE_READ_WORKERS, thread_name_prefix="native-body"
    )
    _ = releases.push_async_callback(asyncio.to_thread, executor.shutdown, cancel_futures=True)
    return NativeTimelineReader(pool, executor)


class TimelineTurnOpening(BaseModel):
    epoch: int
    context_id: OpaqueId
    turn_id: OpaqueId
    seq: Seq
    started_at: Timestamp


class _TimelineWindow(BaseModel):
    head_seq: Seq
    retention_floor: Seq
    scanned_through: Seq
    active_epoch: int | None
    active_context_id: OpaqueId | None
    active_turn_id: OpaqueId | None
    active_turn_started_at: Timestamp | None
    older_before_seq: Seq | None
    fence: list[OpaqueId | None]
    fence_after_seq: Seq | None
    reset_window: bool = False
    quote_eligible: list[Seq]
    items: list[RuntimeEventV2]
    active_drafts: list[ActiveDraftBlock] = Field(default_factory=list)
    turn_openings: list[TimelineTurnOpening] = Field(default_factory=list, exclude_if=not_)
    delivery_mode: UserDeliveryMode = UserDeliveryMode.PREFIX


class TimelinePage(_TimelineWindow):
    server_now: Timestamp


def _chunks(rows: list[reader.EventRow]) -> list[list[reader.EventRow]]:
    return [rows[i : i + MAX_BODY_BATCH] for i in range(0, len(rows), MAX_BODY_BATCH)]


async def resolve_rows(
    request: Request,
    rows: list[reader.EventRow],
    bindings: dict[UUID, reader.RecordBinding],
    mode: UserDeliveryMode,
    *,
    native_reader: Callable[[Request, NativeBodyBatch], tuple[ResolvedTimelineBody, ...]]
    | None = None,
) -> dict[int, ResolvedTimelineBody]:
    groups, native = _body_groups(rows, bindings)
    input_acks = [row for row in rows if row.has_inbox_input]
    resolved: dict[int, ResolvedTimelineBody] = {}
    capabilities: dict[str, RecordBodyCapability] = {}
    probe_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def resolve_native_chunk(key: _NativeBatchKey, chunk: list[reader.EventRow]) -> None:
        agent_id, epoch, checkpoint_id, end = key
        batch = NativeBodyBatch(
            agent_id=agent_id,
            epoch=epoch,
            checkpoint_id=checkpoint_id,
            floor=0,
            sealed_end=end,
            locators=tuple(row.native_locator() for row in chunk),
        )
        bodies = await _read_native_batch(request, batch, native_reader)
        resolved.update((int(body.seq), body) for body in bodies)

    async def resolve_external_chunks(
        binding: reader.RecordBinding, group: list[reader.EventRow]
    ) -> None:
        machine = binding.machine
        async with probe_locks[machine]:
            if machine not in capabilities:
                capabilities[machine] = await probe_record_body_capability(request, machine)
            capability = capabilities[machine]
        for chunk in binding.chunks(group):
            resolved.update(await _resolve_external(request, binding, chunk, mode, capability))

    async def resolve_input_acks() -> None:
        resolved.update(await asyncio.to_thread(_resolve_input_acks, request, input_acks))

    if not (native or groups or input_acks):
        return resolved
    timeout = gateway_config(request).timeline_read_timeout_seconds
    try:
        async with asyncio.timeout(timeout):
            tasks = [
                resolve_native_chunk(key, chunk)
                for key, group in native.items()
                for chunk in _chunks(group)
            ]
            tasks.extend(
                resolve_external_chunks(bindings[key], group) for key, group in groups.items()
            )
            if input_acks:
                tasks.append(resolve_input_acks())
            _ = await asyncio.gather(*tasks)
    except TimeoutError:
        resolved.update(_body_timeouts(rows, resolved))
    return resolved


def _body_timeouts(
    rows: list[reader.EventRow], resolved: dict[int, ResolvedTimelineBody]
) -> dict[int, ResolvedTimelineBody]:
    return {
        row.seq: ResolvedTimelineBody(
            seq=str(row.seq),
            source_key=row.event().source_key,
            body_state=RuntimeBodyState.TIMEOUT,
        )
        for row in rows
        if row.seq not in resolved
        and (row.has_inbox_input or row.binding_id is not None or row.checkpoint_id is not None)
    }


def _resolve_input_acks(
    request: Request, acks: list[reader.EventRow]
) -> dict[int, ResolvedTimelineBody]:
    with gateway_state(request).db_pool.connection() as conn:
        inputs = query_all(
            conn,
            SentRow,
            "SELECT id, agent_id, kind, source, content, payload, created_at, claimed_at "
            "FROM inbound_messages WHERE id=ANY(%s) AND kind='chat' "
            "AND (status='done' OR payload->%s = 'true'::jsonb)",
            ([row.fact_ref for row in acks], EXTERNAL_TIMELINE_PICKUP),
        )
    items = {(row.agent_id, row.id): row_item(row) for row in inputs}
    return {
        row.seq: ResolvedTimelineBody(
            seq=str(row.seq),
            source_key=row.event().source_key,
            body_state=RuntimeBodyState.AVAILABLE,
            item=item,
        )
        for row in acks
        if row.fact_ref is not None
        and (item := items.get((row.agent_id, row.fact_ref))) is not None
    }


type _NativeBatchKey = tuple[int, int, str, int]


def _body_groups(
    rows: list[reader.EventRow], bindings: dict[UUID, reader.RecordBinding]
) -> tuple[dict[UUID, list[reader.EventRow]], dict[_NativeBatchKey, list[reader.EventRow]]]:
    groups: dict[UUID, list[reader.EventRow]] = defaultdict(list)
    native: dict[_NativeBatchKey, list[reader.EventRow]] = defaultdict(list)
    seen: set[tuple[int, int]] = set()
    for row in rows:
        identity = (row.agent_id, row.seq)
        if identity in seen:
            continue
        seen.add(identity)
        if row.binding_id is not None and row.binding_id in bindings:
            groups[row.binding_id].append(row)
        if row.checkpoint_id is not None and row.end_pos is not None:
            native[row.agent_id, row.epoch, row.checkpoint_id, row.end_pos].append(row)
    return groups, native


async def _resolve_external(
    request: Request,
    binding: reader.RecordBinding,
    rows: list[reader.EventRow],
    mode: UserDeliveryMode,
    capability: RecordBodyCapability,
) -> dict[int, ResolvedTimelineBody]:
    try:
        result = await fetch_record_body_batch(
            request, binding.batch(rows), machine=binding.machine, mode=mode, capability=capability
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


async def _read_native_batch(
    request: Request,
    batch: NativeBodyBatch,
    native_reader: Callable[[Request, NativeBodyBatch], tuple[ResolvedTimelineBody, ...]] | None,
) -> tuple[ResolvedTimelineBody, ...]:
    if native_reader is not None:
        return await asyncio.to_thread(native_reader, request, batch)
    resource = state_as(request, NativeTimelineAppState).native_timeline_reader
    rendering = request_timeline_read(request).rendering
    context = copy_context()
    return await asyncio.get_running_loop().run_in_executor(
        resource.executor, lambda: context.run(_resolve_native, resource.pool, batch, rendering)
    )


def _resolve_native(
    pool: ConnectionPool[Connection[DictRow]],
    batch: NativeBodyBatch,
    rendering: TimestampPolicy,
) -> tuple[ResolvedTimelineBody, ...]:
    with pool.connection() as conn:
        return read_native_body_batch(
            conn,
            batch,
            verify_manifest=reader.native_manifest_visible,
            inputs=rendering,
        )


class PageSelector(BaseModel):
    epoch: Literal["previous"] | None = None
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
) -> tuple[
    _TimelineWindow,
    list[reader.EventRow],
    dict[UUID, reader.RecordBinding],
    UserDeliveryMode,
]:
    with gateway_state(request).db_pool.connection() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        try:
            mode = delivery_mode(conn, agent_id, gateway_config(request).user_delivery_mode)
        except LookupError as exc:
            raise HTTPException(404, "Agent not found") from exc
        stream = reader.active_stream(conn, agent_id)
        if stream is None:
            _, _, reset = selector.extent(0, 0)
            return (
                _TimelineWindow(
                    head_seq="0",
                    retention_floor="0",
                    scanned_through="0",
                    active_epoch=None,
                    active_context_id=None,
                    active_turn_id=None,
                    active_turn_started_at=None,
                    older_before_seq=None,
                    fence=[],
                    fence_after_seq=None,
                    reset_window=reset,
                    quote_eligible=[],
                    items=[],
                    delivery_mode=mode,
                ),
                [],
                {},
                mode,
            )
        floor, head = stream.retention_floor, stream.last_seq
        page_floor, page_head = floor, head
        previous = None
        if selector.epoch == "previous":
            previous = reader.previous_epoch_extent(conn, agent_id, stream)
            page_floor, page_head = (
                (floor, floor) if previous is None else (previous.first - 1, previous.last)
            )
        first, last, reset = selector.extent(page_floor, page_head)
        page_rows = (
            []
            if reset or first > last or selector.fence_after_seq is not None
            else reader.page(
                conn,
                agent_id,
                stream,
                first=first,
                edge_floor=max(page_floor + 1, first - MAX_BODY_BATCH),
                last=last,
                epoch=None if previous is None else previous.epoch,
                include_reply_order=True,
            )
        )
        openings = reader.page_turn_openings(conn, agent_id, stream, page_rows, first=first)
        rows = page_rows[1:] if page_rows and page_rows[0].seq < first else page_rows
        bindings = reader.record_bindings(conn, rows)
        return (
            _window(
                conn,
                agent_id,
                stream,
                selector,
                first,
                last,
                rows,
                mode=mode,
                reset=reset,
                page_floor=page_floor,
                openings=openings,
            ),
            rows,
            bindings,
            mode,
        )


def _fence_for_turn(
    conn: Connection,
    agent_id: int,
    stream: reader.Stream,
    active: reader.TurnState | None,
    selector: PageSelector,
) -> list[tuple[int, UUID | None]]:
    if active is None or active.turn_id is None:
        return []
    return reader.turn_fence(
        conn,
        agent_id,
        active.turn_id,
        after=int(selector.fence_after_seq or "0"),
        limit=MAX_BODY_BATCH + 1,
        context_id=stream.context_id,
        turn_opened_seq=active.seq,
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
    mode: UserDeliveryMode,
    reset: bool,
    page_floor: int,
    openings: list[reader.PageTurnOpening],
) -> _TimelineWindow:
    floor, head = stream.retention_floor, stream.last_seq
    active = reader.active_turn_state(conn, agent_id, stream)
    turn = None if active is None else active.turn_id
    turn_started_at = None if active is None else active.started_at
    fence = _fence_for_turn(conn, agent_id, stream, active, selector)
    return _TimelineWindow(
        head_seq=str(head),
        retention_floor=str(floor),
        scanned_through=str(floor if reset else last),
        active_epoch=stream.epoch,
        active_context_id=str(stream.context_id),
        active_turn_id=None if turn is None else str(turn),
        active_turn_started_at=None if turn_started_at is None else format_utc_ms(turn_started_at),
        older_before_seq=str(first) if first > page_floor + 1 and first <= last else None,
        fence=[str(block) if block is not None else None for _, block in fence[:MAX_BODY_BATCH]],
        fence_after_seq=str(fence[MAX_BODY_BATCH - 1][0]) if len(fence) > MAX_BODY_BATCH else None,
        reset_window=reset,
        quote_eligible=[str(row.seq) for row in rows if row.can_quote],
        items=[],
        turn_openings=[
            TimelineTurnOpening(
                epoch=opened.epoch,
                context_id=str(opened.context_id),
                turn_id=str(opened.turn_id),
                seq=str(opened.seq),
                started_at=format_utc_ms(opened.started_at),
            )
            for opened in openings
        ],
        delivery_mode=mode,
    )


def _reply_publication_key(item: TimelineItem) -> str | None:
    if item.publication_key is not None:
        return item.publication_key
    if item.source_message_id is not None and item.source_block_idx is not None:
        return f"assistant:{item.source_message_id}:0.{item.source_block_idx}"
    return None


def event_body(kind: RuntimeEventKind, item: TimelineItem) -> RuntimeEventBody:
    match kind:
        case RuntimeEventKind.INPUT:
            return _input_body(item)
        case RuntimeEventKind.REPLY:
            return RuntimeReplyBody(
                text=item.payload,
                created_at=item.created_at,
                user_facing=item.user_facing,
                publication_key=_reply_publication_key(item),
                activity_pending=item.activity_pending,
            )
        case RuntimeEventKind.REASONING:
            return RuntimeReasoningBody(
                text=item.payload,
                created_at=item.created_at,
                reasoning_tokens=item.reasoning_tokens,
            )
        case RuntimeEventKind.TOOL_CALL:
            return RuntimeToolCallBody(
                text=item.payload,
                created_at=item.created_at,
                source=item.source,
                activity_pending=item.activity_pending,
                sdk_calls=item.sdk_calls,
            )
        case RuntimeEventKind.TOOL_RESULT:
            return RuntimeToolResultBody(
                text=item.payload,
                created_at=item.created_at,
            )
        case RuntimeEventKind.ATTACHMENT:
            return RuntimeAttachmentBody(
                text=item.payload,
                created_at=item.created_at,
                images=item.images,
                image_dimensions=item.image_dimensions,
                image_captions=item.image_captions,
                files=item.files,
            )
        case RuntimeEventKind.COMPACT:
            return RuntimeCompactBody(
                text=item.payload,
                created_at=item.created_at,
                compact_id=item.compact_id,
                compact_kind="request" if item.kind == "inbound_compact_request" else "summary",
            )
        case _:
            return RuntimeTextBody(
                text=item.payload,
                created_at=item.created_at,
                source=item.source,
                show_timestamp=item.show_timestamp,
            )


def _input_body(item: TimelineItem) -> RuntimeInputBody:
    return RuntimeInputBody(
        text=item.payload,
        created_at=item.created_at,
        source=item.source,
        inbound_id=item.inbound_id,
        browser_send_id=browser_send_id(item.browser_send_id) if item.source == "user" else None,
        quote=item.quote,
        images=item.images,
        image_dimensions=item.image_dimensions,
        files=item.files,
    )


def _has_external_pending(
    rows: list[reader.EventRow], resolved: dict[int, ResolvedTimelineBody]
) -> bool:
    return any(
        row.binding_id is not None
        and (entry := resolved.get(row.seq)) is not None
        and entry.item is not None
        and bool(entry.item.activity_pending)
        for row in rows
    )


def _settled_event(
    row: reader.EventRow,
    entry: ResolvedTimelineBody | None,
    *,
    clear_pending: bool,
) -> RuntimeEventV2:
    item = entry.item if entry is not None else None
    if item is not None and clear_pending and row.binding_id is not None and item.activity_pending:
        item = item.model_copy(update={"activity_pending": None})
    presented_kind = RuntimeEventKind.INPUT if row.has_inbox_input else None
    body = (
        event_body(presented_kind or RuntimeEventKind(row.kind), item) if item is not None else None
    )
    pickup = _verified_reply_pickup(row, body)
    return row.event(
        body,
        state=entry.body_state if entry is not None else None,
        source_identity=_source_identity(item),
        kind=presented_kind,
        reply_before_pickup_id=pickup,
        reply_before_work_block_id=None if pickup is None else row.reply_before_work_block_id,
    )


def _verified_reply_pickup(row: reader.EventRow, body: RuntimeEventBody | None) -> int | None:
    if (
        row.reply_before_pickup_id is not None
        and isinstance(body, RuntimeReplyBody)
        and body.user_facing
        and not body.activity_pending
        and reply_text_digest(body.text) == row.reply_order_digest
    ):
        return row.reply_before_pickup_id
    return None


def _source_identity(item: TimelineItem | None) -> RuntimeSourceIdentity | None:
    if item is None or (item.source_message_id is None and item.source_inbound_id is None):
        return None
    return RuntimeSourceIdentity(
        message_id=item.source_message_id,
        inbound_id=item.source_inbound_id,
        block_idx=item.source_block_idx,
    )


def _allows_live_drafts(selector: PageSelector, window: _TimelineWindow) -> bool:
    return (
        window.active_turn_id is not None
        and not window.reset_window
        and selector.epoch is None
        and selector.before_seq is None
        and selector.around_seq is None
        and selector.fence_after_seq is None
    )


def draft_visible(
    block: ActiveDraftBlock,
    fenced: set[str],
    *,
    has_fenced: bool,
    committed: set[tuple[str, str]] | None = None,
) -> bool:
    if block.block_id in fenced:
        return False
    if committed and block.block_id is not None and (block.block_id, block.kind) in committed:
        return False
    return not (has_fenced and (block.block_id is None or block.block_id.startswith("live_")))


async def _attach_active_drafts(
    request: Request, agent_id: int, selector: PageSelector, window: _TimelineWindow
) -> None:
    if not _allows_live_drafts(selector, window):
        return
    drafts = await read_live_drafts(gateway_state(request).bus, agent_id)
    if drafts is None or (drafts.epoch, drafts.context_id, drafts.turn_id) != (
        window.active_epoch,
        window.active_context_id,
        window.active_turn_id,
    ):
        return
    fenced = {block for block in window.fence if block is not None}
    has_fenced = bool(window.fence)
    committed = {
        (item.block_id, item.kind.value)
        for item in window.items
        if item.block_id is not None
        and item.kind in _FENCED_BLOCK_KINDS
        and item.epoch == window.active_epoch
        and item.context_id == window.active_context_id
    }
    window.active_drafts.extend(
        block
        for block in drafts.blocks
        if draft_visible(block, fenced, has_fenced=has_fenced, committed=committed)
    )


@router.get("/api/agents/{agent_id}/timeline/v2", dependencies=[Depends(deny_isolated_result_read)])
async def get_runtime_timeline(
    agent_id: int,
    request: Request,
    epoch: Annotated[Literal["previous"] | None, Query()] = None,
    after_seq: Annotated[Seq | None, Query()] = None,
    through_seq: Annotated[Seq | None, Query()] = None,
    before_seq: Annotated[Seq | None, Query()] = None,
    around_seq: Annotated[Seq | None, Query()] = None,
    fence_after_seq: Annotated[Seq | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_BODY_BATCH)] = MAX_BODY_BATCH,
) -> TimelinePage:
    selectors = (after_seq, before_seq or epoch, around_seq, fence_after_seq)
    if sum(value is not None for value in selectors) > 1 or (
        through_seq is not None and after_seq is None
    ):
        raise HTTPException(422, "Timeline selectors are mutually exclusive")
    selector = PageSelector(
        epoch=epoch,
        after_seq=after_seq,
        through_seq=through_seq,
        before_seq=before_seq,
        around_seq=around_seq,
        fence_after_seq=fence_after_seq,
        limit=limit,
    )
    window, rows, bindings, mode = await asyncio.to_thread(_snapshot, request, agent_id, selector)
    resolved = await resolve_rows(request, rows, bindings, mode)
    clear_pending = _has_external_pending(rows, resolved) and not await agent_is_running(
        request, agent_id
    )
    window.items.extend(
        _settled_event(
            row,
            resolved.get(row.seq),
            clear_pending=clear_pending,
        )
        for row in rows
    )
    await _attach_active_drafts(request, agent_id, selector, window)
    return TimelinePage.model_validate(
        {**dict(window), "server_now": format_utc_ms(gateway_clock(request).now())}
    )
