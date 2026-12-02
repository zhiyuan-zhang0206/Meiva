from __future__ import annotations

from collections.abc import Mapping, Sequence
from uuid import UUID

import psycopg
from langchain_core.messages import BaseMessage
from psycopg.rows import DictRow, dict_row, scalar_row

from base.agents.history.checkpoint_segment import (
    CheckpointSegmentReader,
    SegmentMessages,
    read_native_body_batch,
)
from base.agents.history.checkpoint_serde import STATIC_CHECKPOINT_MSGPACK_TYPES
from base.agents.history.checkpoint_serializer import CheckpointSerializer
from base.agents.history.postgres.checkpoint_postgres_walks import HistoryPostgresSaver
from base.agents.history.runtime_locators import NativeBodyBatch, anchor_digest
from base.agents.history.timeline import build_timeline_items
from base.agents.history.timeline_item import TimelineItem
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.runtime_events import reader
from base.api_contracts.runtime_event import RuntimeBodyState, RuntimeEventKind
from scripts.data_plane_ops.runtime_timeline_activation.contracts import (
    TURN_CONTROL_KINDS,
    AgentRow,
    EpochRow,
    VerificationError,
    append_chunked,
    ensure_stream_row,
    fetch_tail_rows,
)
from services.agent_runner.agent_host.runtime_timeline import (
    TimelineScope,
    item_kind,
    timeline_id,
)
from services.agent_runner.agent_host.timeline.native import (
    project_native_messages,
    reuse_native_bodies,
)


def load_native_segments(dsn: str, agent_id: int) -> tuple[SegmentMessages, ...]:
    serde = CheckpointSerializer(allowed_msgpack_modules=STATIC_CHECKPOINT_MSGPACK_TYPES)
    with psycopg.Connection[DictRow].connect(dsn, autocommit=True, row_factory=dict_row) as conn:
        seg_reader = CheckpointSegmentReader(
            agent_id, conn, HistoryPostgresSaver(conn=conn, serde=serde)
        )
        boundaries = seg_reader.load_boundary_shapes()
        latest = seg_reader.read_latest()
        if latest is None:
            return ()
        segments: list[SegmentMessages] = [
            seg_reader.read_segment(shape.checkpoint_id)
            for shape in boundaries
            if shape.checkpoint_id != latest.checkpoint_id
        ]
        segments.append(latest)
        return tuple(segments)


def _segment_messages(segment: SegmentMessages) -> tuple[BaseMessage, ...]:
    return (*((segment.head,) if segment.head is not None else ()), *segment.body)


def _resolve_native_event(
    row: reader.EventRow,
    by_ckpt: Mapping[str, tuple[BaseMessage, ...]],
    projected_cache: dict[str, dict[str, TimelineItem]],
) -> tuple[RuntimeEventKind, str]:
    ckpt_id = row.checkpoint_id
    start_pos = row.start_pos
    end_pos = row.end_pos
    block_pos = row.block_pos
    digest = row.anchor_digest
    if (
        ckpt_id is None
        or start_pos is None
        or end_pos is None
        or block_pos is None
        or digest is None
    ):
        raise VerificationError(f"Native tail event seq={row.seq} lacks checkpoint locator")
    messages = by_ckpt.get(ckpt_id)
    if messages is None or len(messages) != end_pos or start_pos >= len(messages):
        raise VerificationError(f"Native tail event seq={row.seq} checkpoint shape mismatch")
    if anchor_digest(messages[start_pos].model_dump(mode="json")) != digest.hex():
        raise VerificationError(f"Native tail event seq={row.seq} anchor digest mismatch")
    by_id = projected_cache.get(ckpt_id)
    if by_id is None:
        items, _ = build_timeline_items(messages, inputs=TimestampPolicy.off())
        by_id = {item.item_id: item for item in items}
        projected_cache[ckpt_id] = by_id
    rendered = by_id.get(f"{start_pos}.{block_pos}")
    if rendered is None:
        raise VerificationError(
            f"Native tail event seq={row.seq} did not resolve {start_pos}.{block_pos}"
        )
    return RuntimeEventKind(row.kind), rendered.payload


def _normalize_native_kind(kind: RuntimeEventKind) -> RuntimeEventKind:
    return RuntimeEventKind.SYSTEM_RETURN if kind is RuntimeEventKind.STANDING_NOTE else kind


def _v1_native_pairs(segment: SegmentMessages) -> list[tuple[RuntimeEventKind, str]]:
    v1_items, _ = build_timeline_items(_segment_messages(segment), inputs=TimestampPolicy.off())
    pairs: list[tuple[RuntimeEventKind, str]] = []
    for item in v1_items:
        kind = item_kind(item)
        if kind is not None:
            pairs.append((kind, item.payload))
    return pairs


async def _verify_native_tail(
    conn: psycopg.AsyncConnection,
    target: AgentRow,
    segments: Sequence[SegmentMessages],
    context_id: UUID,
    last_seq: int,
    *,
    verify_tail: int,
) -> tuple[int, int]:
    if not segments:
        return 0, 0
    by_ckpt = {seg.checkpoint_id: _segment_messages(seg) for seg in segments}
    rows = await fetch_tail_rows(conn, target.id, context_id, last_seq, verify_tail)
    projected_cache: dict[str, dict[str, TimelineItem]] = {}
    v2_pairs = [_resolve_native_event(row, by_ckpt, projected_cache) for row in rows]
    v1_all = _v1_native_pairs(segments[-1])
    v1_tail = v1_all[-verify_tail:]

    if len(segments) == 1:
        v2_norm = [(_normalize_native_kind(k), text) for k, text in v2_pairs]
        v1_norm = [(_normalize_native_kind(k), text) for k, text in v1_tail]
        if v2_norm != v1_norm:
            raise VerificationError(
                f"Native V2/V1 tail mismatch: v2={len(v2_norm)} vs v1={len(v1_norm)}"
            )
    else:
        async with conn.cursor(row_factory=scalar_row) as cur:
            _ = await cur.execute(
                "SELECT count(*) FROM agent_runtime_events "
                "WHERE agent_id = %s AND context_id = %s "
                "  AND (visible OR kind = 'context_membership')",
                (target.id, context_id),
            )
            counted = await cur.fetchone()
        active_count = counted if isinstance(counted, int) else 0
        if active_count < len(v1_all):
            raise VerificationError(
                f"Native multi-segment active context missing items: {active_count} < {len(v1_all)}"
            )
    return len(v2_pairs), len(v1_tail)


async def activate_native_tx(
    conn: psycopg.AsyncConnection,
    target: AgentRow,
    epoch: EpochRow,
    segments: Sequence[SegmentMessages],
    *,
    verify_tail: int,
) -> tuple[int, int, int, int]:
    origin = f"{target.id}/{epoch.seq}/native"
    first_context = timeline_id(origin, "context")
    stream = await ensure_stream_row(conn, target.id, epoch.seq, first_context)
    base_context = stream.context_id if stream.epoch == epoch.seq else first_context
    before_seq = stream.last_seq
    head = before_seq
    final_context = base_context

    for idx, seg in enumerate(segments):
        messages = _segment_messages(seg)
        context_id = base_context if idx == 0 else timeline_id(origin, seg.checkpoint_id)
        scope = TimelineScope(epoch.seq, context_id, target.mode, reference_ready=False)
        turn_id = timeline_id(origin, f"backfill/{seg.checkpoint_id}")
        body_events, _ = project_native_messages(
            target.id,
            epoch.seq,
            context_id,
            turn_id,
            seg.checkpoint_id,
            messages,
            0,
            scope,
            emit_publications=False,
        )
        body_events, _ = await reuse_native_bodies(
            conn, target.id, epoch.seq, context_id, body_events, []
        )
        head = await append_chunked(conn, target.id, head, body_events)
        final_context = context_id

    _ = await conn.execute(
        "UPDATE agent_runtime_streams SET active = TRUE, last_seq = %s, epoch = %s, context_id = %s "
        "WHERE agent_id = %s",
        (head, epoch.seq, final_context, target.id),
    )
    v2_tail, v1_tail = await _verify_native_tail(
        conn, target, segments, final_context, head, verify_tail=verify_tail
    )
    return head - before_seq, head, v2_tail, v1_tail


def verify_committed_native_bodies(dsn: str, agent_id: int, verify_tail: int) -> None:
    with psycopg.connect(dsn, autocommit=True) as read_conn:
        stream = reader.active_stream(read_conn, agent_id)
        if stream is None or stream.last_seq == 0:
            return
        first = max(stream.retention_floor + 1, stream.last_seq - verify_tail + 1)
        rows = [
            row
            for row in reader.page(read_conn, agent_id, stream, first=first, last=stream.last_seq)
            if row.kind not in TURN_CONTROL_KINDS and row.checkpoint_id is not None
        ]
    grouped: dict[tuple[int, int, str, int], list[reader.EventRow]] = {}
    for row in rows:
        if row.checkpoint_id is not None and row.end_pos is not None:
            grouped.setdefault(
                (row.agent_id, row.epoch, row.checkpoint_id, row.end_pos), []
            ).append(row)
    with psycopg.Connection[DictRow].connect(dsn, autocommit=True, row_factory=dict_row) as conn:
        for (aid, epoch, ckpt_id, end_pos), group in grouped.items():
            batch = NativeBodyBatch(
                agent_id=aid,
                epoch=epoch,
                checkpoint_id=ckpt_id,
                floor=0,
                sealed_end=end_pos,
                locators=tuple(row.native_locator() for row in group),
            )
            bodies = read_native_body_batch(
                conn,
                batch,
                verify_manifest=reader.native_manifest_visible,
                inputs=TimestampPolicy.off(),
            )
            if any(body.body_state is not RuntimeBodyState.AVAILABLE for body in bodies):
                raise VerificationError(
                    f"post-commit read_native_body_batch returned non-AVAILABLE for agent {agent_id}"
                )
