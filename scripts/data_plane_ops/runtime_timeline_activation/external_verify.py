from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from uuid import UUID

import psycopg

from base.agents.history.timeline_item import TimelineItem
from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.record.harness import (
    input_wire_ids,
    record_file,
    wire_id,
)
from base.agents.history.transcript_timeline.record.read import (
    read_sealed_record_bodies,
    read_window,
)
from base.agents.history.transcript_timeline.sent import (
    RecordInputScope,
    load_sealed_sent_rows,
    sent_inputs,
)
from base.agents.runtime_events import reader
from base.api_contracts.agent_contract import Harness
from base.api_contracts.runtime_event import RuntimeEventKind
from base.db.rows import aquery_one
from base.lm.harness.session.transcript.record_file import RecordFile, UnreadRows
from scripts.data_plane_ops.runtime_timeline_activation.contracts import (
    AgentRow,
    ExternalPrepared,
    VerificationError,
    fetch_tail_rows,
)
from services.agent_runner.agent_host.runtime_timeline import item_kind
from services.agent_runner.agent_host.scheduling.record_recovery.model import RecoveryBinding


async def _resolve_external_v2_pairs(
    file: RecordFile,
    record_binding: reader.RecordBinding,
    rows: list[reader.EventRow],
    *,
    start_anchor: str,
    policy: ReplyPolicy,
    inputs: Mapping[str, Sequence[TimelineItem]],
    unread: UnreadRows,
) -> list[tuple[RuntimeEventKind, str]]:
    if not rows:
        return []
    resolved: dict[str, TimelineItem] = {}
    for chunk in record_binding.chunks(rows):
        resolved.update(
            await asyncio.to_thread(
                read_sealed_record_bodies,
                file,
                record_binding.batch(chunk),
                start_anchor=start_anchor,
                policy=policy,
                render_tool=format_tool_use,
                load_sent=lambda _until, _wanted: inputs,
                unread=unread,
            )
        )
    if len(resolved) != len(rows):
        raise VerificationError(
            f"V2 body resolution returned {len(resolved)}/{len(rows)} tail items"
        )
    pairs: list[tuple[RuntimeEventKind, str]] = []
    for row in rows:
        item = resolved.get(str(row.seq))
        if item is None:
            raise VerificationError(f"missing V2 body for seq={row.seq}")
        pairs.append((RuntimeEventKind(row.kind), item.payload))
    return pairs


async def _read_external_v1_pairs(
    file: RecordFile,
    *,
    harness: str,
    verify_tail: int,
    policy: ReplyPolicy,
    inputs: Mapping[str, Sequence[TimelineItem]],
    unread: UnreadRows,
    floor: int,
    pickup_ids: set[int],
) -> list[tuple[RuntimeEventKind, str]]:
    pairs: list[tuple[RuntimeEventKind, str]] = []
    before: int | None = None
    for _ in range(verify_tail):
        window = await asyncio.to_thread(
            read_window,
            file,
            harness=harness,
            limit=verify_tail - len(pairs),
            before=before,
            policy=policy,
            render_tool=format_tool_use,
            load_sent=lambda _until, _wanted: inputs,
            unread=unread,
            floor=floor,
        )
        page: list[tuple[RuntimeEventKind, str]] = []
        for entry in window.items:
            if entry.item.inbound_id in pickup_ids:
                continue
            kind = item_kind(entry.item)
            if kind is None or (entry.item.kind == "agent_chat" and entry.item.activity_pending):
                continue
            page.append((kind, entry.item.payload))
        pairs[:0] = page
        if len(pairs) >= verify_tail or not window.has_more or not window.items:
            break
        older = min(entry.offset for entry in window.items)
        if older <= floor or (before is not None and older >= before):
            break
        before = older
    return pairs


def _assert_external_tail_match(
    v2_pairs: Sequence[tuple[RuntimeEventKind, str]],
    v1_pairs: Sequence[tuple[RuntimeEventKind, str]],
    verify_tail: int,
) -> None:
    if len(v1_pairs) < verify_tail and len(v2_pairs) != len(v1_pairs):
        raise VerificationError(
            f"V2/V1 tail count mismatch: v2={len(v2_pairs)} vs v1={len(v1_pairs)}"
        )
    compare_len = min(len(v1_pairs), len(v2_pairs), verify_tail)
    if compare_len > 0 and list(v2_pairs[-compare_len:]) != list(v1_pairs[-compare_len:]):
        raise VerificationError(
            f"V2/V1 tail content mismatch over last {compare_len} items "
            f"(v2={len(v2_pairs)}, v1={len(v1_pairs)})"
        )


async def verify_external_tail(
    conn: psycopg.AsyncConnection,
    target: AgentRow,
    binding: RecoveryBinding,
    prepared: ExternalPrepared,
    context_id: UUID,
    last_seq: int,
    *,
    verify_tail: int,
    pickup_ids: set[int],
    unread: UnreadRows,
) -> tuple[int, int]:
    rows = await fetch_tail_rows(
        conn, target.id, context_id, last_seq, verify_tail, binding_id=binding.binding_id
    )
    record_binding = await aquery_one(
        conn,
        reader.RecordBinding,
        """
        SELECT b.agent_id, b.epoch, b.harness, b.session_id, b.binding_id, b.machine,
               b.revision AS binding_revision, b.placement_revision, w.record_revision,
               w.epoch_start AS floor, w.complete_position AS sealed_end,
               w.anchor_digest AS seal_anchor
        FROM runtime_record_bindings b
        JOIN runtime_source_watermarks w USING (binding_id)
        WHERE b.binding_id = %s AND b.session_id IS NOT NULL
          AND w.source_kind = 'record' AND w.seal_id IS NOT NULL
        """,
        (binding.binding_id,),
    )
    if record_binding is None:
        raise VerificationError("activated binding is not visible to reader.record_bindings")

    scope = RecordInputScope(binding.epoch, binding.harness)
    sent = await load_sealed_sent_rows(
        conn,
        target.id,
        wanted=input_wire_ids(target.harness, prepared.rows),
        wire_id=lambda key: wire_id(target.harness, key),
        scope=scope,
    )
    inputs = sent_inputs(sent.rows, scope=scope)
    policy = ReplyPolicy(target.mode == "prefix", target.mode)
    file = (
        RecordFile(prepared.record_path)
        if target.harness == Harness.ANTIGRAVITY.value
        else record_file(target.harness, prepared.record_path)
    )
    v2_pairs = await _resolve_external_v2_pairs(
        file,
        record_binding,
        rows,
        start_anchor=prepared.start_cut.anchor_digest,
        policy=policy,
        inputs=inputs,
        unread=unread,
    )
    v1_pairs = await _read_external_v1_pairs(
        file,
        harness=target.harness,
        verify_tail=verify_tail,
        policy=policy,
        inputs=inputs,
        unread=unread,
        floor=prepared.start_cut.position,
        pickup_ids=pickup_ids,
    )
    _assert_external_tail_match(v2_pairs, v1_pairs, verify_tail)
    return len(v2_pairs), len(v1_pairs)
