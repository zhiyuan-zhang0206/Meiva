from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection

from base.agents.history.runtime_locators import anchor_digest, source_key
from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.project import Projected, ProjectedItem
from base.agents.history.transcript_timeline.record.harness import (
    input_wire_ids,
    reply_key,
    wire_id,
)
from base.agents.history.transcript_timeline.record.read import project_confirmed_rows
from base.agents.history.transcript_timeline.sent import load_sealed_sent_rows, sent_inputs
from base.agents.messages.inbound import EXTERNAL_TIMELINE_PENDING
from base.agents.runtime_events.model import EffectIntent, IndexedEvent
from base.api_contracts.runtime_event import RuntimeEventKind, RuntimeProvenance
from base.api_contracts.user_delivery import UserDeliveryMode
from base.lm.harness.antigravity.transcript.input_store import ROW_KEY
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError
from services.agent_runner.agent_host.runtime_timeline import (
    TimelineScope,
    active_scope,
    append_batches,
    external_timeline_origin,
    item_kind,
    publication_intent,
    timeline_id,
    turn_event,
)
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import StaleSourceError
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    PreparedSource,
    RecoveryBinding,
)
from services.agent_runner.agent_host.scheduling.record_recovery.timeline_turns import (
    RecordTurnIds,
    record_turn_ids,
)


@dataclass(frozen=True)
class RecordTimeline:
    mode: UserDeliveryMode
    unread: UnreadRows

    async def __call__(
        self, conn: AsyncConnection, incarnation: RuntimeIncarnation, source: PreparedSource
    ) -> int | None:
        lease = incarnation.write_lease
        binding = source.binding
        if source.watermark.source_kind != RECORD or not source.batch.candidates:
            return None
        scope = await active_scope(conn, incarnation.agent_id, self.mode)
        if scope is None:
            return None
        if binding.state not in ("active", "recovering"):
            logger.warning(
                "record timeline seal refused for agent {} epoch {} (binding {}): "
                "unexpected binding state {!r}",
                binding.agent_id,
                binding.epoch,
                binding.binding_id,
                binding.state,
            )
            raise StaleSourceError("record timeline requires an active or recovering binding")
        if (
            lease is None
            or lease.epoch is None
            or (binding.state == "active" and lease.epoch != binding.epoch)
            or (binding.state == "recovering" and lease.epoch < binding.epoch)
        ):
            logger.warning(
                "record timeline seal refused for agent {} epoch {} state={}: "
                "write lease epoch {} does not cover binding",
                binding.agent_id,
                binding.epoch,
                binding.state,
                None if lease is None else lease.epoch,
            )
            raise StaleIncarnationError("record timeline write lease does not cover binding epoch")
        rows, projected = await self._project(conn, source, scope)
        origin = external_timeline_origin(binding.epoch, binding.harness, binding.session_id)
        context = await _epoch_context_id(conn, binding.agent_id, binding.epoch, scope, origin)
        turns = await record_turn_ids(conn, source, origin, context, projected)
        events, effects = index_record_rows(
            binding,
            source.watermark.legacy_settled_cut,
            scope,
            context,
            turns,
            rows,
            projected,
        )
        head = await append_batches(
            conn,
            incarnation,
            binding.epoch,
            context,
            events,
            effects,
            allow_prior_epoch=binding.state == "recovering",
        )
        await clear_external_timeline_pending(conn, binding.agent_id, projected)
        return head

    async def _project(
        self,
        conn: AsyncConnection,
        source: PreparedSource,
        scope: TimelineScope,
    ) -> tuple[tuple[FileRow, ...], Projected]:
        binding = source.binding
        rows = tuple(
            FileRow(item.main_offset, item.record_end, item.data)
            for item in source.batch.candidates
            if item.main_offset is not None and item.record_end is not None
        )
        projected = await project_record_rows(
            conn,
            binding.agent_id,
            binding.harness,
            rows,
            input_keys=dict(source.timeline_input_keys),
            mode=scope.mode,
            unread=self.unread,
        )
        return rows, projected


async def _epoch_context_id(
    conn: AsyncConnection,
    agent_id: int,
    epoch: int,
    scope: TimelineScope,
    origin: str,
) -> UUID:
    if scope.epoch == epoch:
        return scope.context_id
    row = await (
        await conn.execute(
            "SELECT context_id FROM agent_runtime_events "
            "WHERE agent_id=%s AND epoch=%s ORDER BY seq DESC LIMIT 1",
            (agent_id, epoch),
        )
    ).fetchone()
    if row is not None and isinstance(row[0], UUID):
        return row[0]
    return timeline_id(origin, "context")


async def project_record_rows(
    conn: AsyncConnection,
    agent_id: int,
    harness: str,
    rows: Sequence[FileRow],
    *,
    input_keys: dict[int, str],
    mode: str,
    unread: UnreadRows,
) -> Projected:
    projection_rows = tuple(
        FileRow(row.offset, row.end, {**row.row, ROW_KEY: key})
        if (key := input_keys.get(row.offset)) is not None
        else row
        for row in rows
    )
    sent = await load_sealed_sent_rows(
        conn,
        agent_id,
        wanted=input_wire_ids(harness, projection_rows),
        wire_id=lambda key: wire_id(harness, key),
    )
    inputs = sent_inputs(sent.rows)
    return project_confirmed_rows(
        projection_rows,
        harness,
        policy=ReplyPolicy(mode == "prefix", mode),
        render_tool=format_tool_use,
        unread=unread,
        load_sent=lambda _until, _wanted: inputs,
    )


async def clear_external_timeline_pending(
    conn: AsyncConnection, agent_id: int, projected: Projected
) -> None:
    inbound_ids = list(
        dict.fromkeys(
            entry.item.inbound_id
            for entry in projected.items
            if entry.item.kind == "inbound_chat" and entry.item.inbound_id is not None
        )
    )
    if not inbound_ids:
        return
    _ = await conn.execute(
        "UPDATE inbound_messages SET payload = payload - %s "
        "WHERE agent_id = %s AND id = ANY(%s) AND (payload ? %s)",
        (EXTERNAL_TIMELINE_PENDING, agent_id, inbound_ids, EXTERNAL_TIMELINE_PENDING),
    )


def index_record_rows(
    binding: RecoveryBinding,
    legacy_settled_cut: int,
    scope: TimelineScope,
    context: UUID,
    turns: RecordTurnIds,
    rows: Sequence[FileRow],
    projected: Projected,
) -> tuple[list[IndexedEvent], list[EffectIntent]]:
    by_offset = {row.offset: row for row in rows}
    events: list[IndexedEvent] = []
    effects: list[EffectIntent] = []
    known_turns: dict[str, None] = {}
    for entry in projected.items:
        row = by_offset.get(entry.offset)
        kind = item_kind(entry.item)
        if row is None or kind is None:
            continue
        turn = turns.id_for(entry.turn) if entry.turn else None
        if turn is not None and entry.turn not in known_turns:
            events.append(
                turn_event(binding.agent_id, binding.epoch, context, turn, boundary="opened")
            )
            if entry.turn is not None:
                known_turns[entry.turn] = None
        event = _located_event(entry, binding, context, turns.origin, row, turn, kind)
        events.append(event)
        if kind is RuntimeEventKind.REPLY and row.offset >= legacy_settled_cut:
            business_key = reply_key(binding.harness, entry.key, binding.session_id)
            intent = publication_intent(entry.item, event.source_key, business_key, scope)
            if intent is not None:
                effects.append(intent)
    for closed in projected.closed_turn_ids:
        turn = turns.id_for(closed)
        events.append(turn_event(binding.agent_id, binding.epoch, context, turn, boundary="ended"))
    return events, effects


def _located_event(
    entry: ProjectedItem,
    binding: RecoveryBinding,
    context: UUID,
    origin: str,
    row: FileRow,
    turn: UUID | None,
    kind: RuntimeEventKind,
) -> IndexedEvent:
    block = int(entry.item.item_id.rsplit(".", 1)[-1])
    anchor = anchor_digest(row.row)
    key = source_key(binding.agent_id, origin, f"{entry.key}/{block}", kind.value)
    return IndexedEvent(
        epoch=binding.epoch,
        context_id=context,
        kind=kind,
        source_key=key,
        semantic_digest=anchor,
        provenance=RuntimeProvenance.INBOUND
        if kind is RuntimeEventKind.INPUT
        else RuntimeProvenance.PROVIDER,
        turn_id=turn,
        block_id=timeline_id(origin, entry.call_id or entry.block or f"{entry.key}/{block}"),
        visible=True,
        quote_eligible=not entry.item.activity_pending,
        binding_id=binding.binding_id,
        start_pos=row.offset,
        end_pos=row.end,
        block_pos=block,
        anchor_digest=anchor,
    )
