from dataclasses import dataclass

from psycopg import AsyncConnection

from base.agents.history.runtime_locators import anchor_digest, source_key
from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.record.harness import reply_key
from base.agents.history.transcript_timeline.record.read import project_confirmed_rows
from base.agents.runtime_events.model import EffectIntent, IndexedEvent
from base.api_contracts.runtime_event import RuntimeEventKind, RuntimeProvenance
from base.api_contracts.user_delivery import UserDeliveryMode
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.runtime_timeline import (
    active_scope,
    append_batches,
    item_kind,
    publication_intent,
    timeline_id,
    turn_event,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import RECORD, PreparedSource


@dataclass(frozen=True)
class RecordTimeline:
    mode: UserDeliveryMode
    unread: UnreadRows

    async def __call__(
        self, conn: AsyncConnection, incarnation: RuntimeIncarnation, source: PreparedSource
    ) -> int | None:
        lease = incarnation.write_lease
        binding = source.binding
        if (
            source.watermark.source_kind != RECORD
            or binding.state != "active"
            or lease is None
            or lease.epoch != binding.epoch
            or not source.batch.candidates
        ):
            return None
        scope = await active_scope(conn, incarnation.agent_id, self.mode)
        if scope is None:
            return None
        rows = tuple(
            FileRow(item.main_offset, item.record_end, item.data)
            for item in source.batch.candidates
            if item.main_offset is not None and item.record_end is not None
        )
        by_offset = {row.offset: row for row in rows}
        projected = project_confirmed_rows(
            rows,
            binding.harness,
            policy=ReplyPolicy(scope.mode == "prefix", scope.mode),
            render_tool=format_tool_use,
            unread=self.unread,
        )
        origin = f"{binding.epoch}/{binding.harness}/{binding.session_id}"
        context = (
            scope.context_id if scope.epoch == binding.epoch else timeline_id(origin, "context")
        )
        events: list[IndexedEvent] = []
        effects: list[EffectIntent] = []
        known_turns: dict[str, None] = {}
        for entry in projected.items:
            row = by_offset.get(entry.offset)
            kind = item_kind(entry.item)
            if row is None or kind is None:
                continue
            turn = timeline_id(origin, entry.turn) if entry.turn else None
            if turn is not None and entry.turn not in known_turns:
                events.append(
                    turn_event(binding.agent_id, binding.epoch, context, turn, boundary="opened")
                )
                if entry.turn is not None:
                    known_turns[entry.turn] = None
            block = int(entry.item.item_id.rsplit(".", 1)[-1])
            anchor = anchor_digest(row.row)
            key = source_key(binding.agent_id, origin, f"{entry.key}/{block}", kind.value)
            events.append(
                IndexedEvent(
                    epoch=binding.epoch,
                    context_id=context,
                    kind=kind,
                    source_key=key,
                    semantic_digest=anchor,
                    provenance=RuntimeProvenance.PROVIDER,
                    turn_id=turn,
                    block_id=timeline_id(origin, entry.call_id or f"{entry.key}/{block}"),
                    visible=True,
                    quote_eligible=not entry.item.activity_pending,
                    binding_id=binding.binding_id,
                    start_pos=row.offset,
                    end_pos=row.end,
                    block_pos=block,
                    anchor_digest=anchor,
                )
            )
            if kind is RuntimeEventKind.REPLY and row.offset >= source.watermark.legacy_settled_cut:
                business_key = reply_key(binding.harness, entry.key, binding.session_id)
                intent = publication_intent(entry.item, key, business_key, scope)
                if intent is not None:
                    effects.append(intent)
        if projected.turns_closed and known_turns:
            turn = timeline_id(origin, next(reversed(known_turns)))
            events.append(
                turn_event(binding.agent_id, binding.epoch, context, turn, boundary="ended")
            )
        return await append_batches(conn, incarnation, binding.epoch, context, events, effects)
