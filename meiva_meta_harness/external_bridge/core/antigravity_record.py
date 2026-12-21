"""Project the selected Cascade's complete transcript rows at the Bridge boundary."""

import json
from dataclasses import dataclass, field, replace
from hashlib import sha256
from os import stat_result
from pathlib import Path

from base.api_contracts.agent_contract import Harness
from base.api_contracts.external_bridge.wire import (
    BridgePayload,
    BridgeProjection,
    BridgeProjectionReset,
)
from base.api_contracts.harness.arp.events import HarnessCause
from base.api_contracts.harness.values import TimelineItem
from base.lm.harness.antigravity.transcript.window import (
    EntryParser,
    desktop_input_id,
    system_message_subagent,
)
from base.lm.harness.session.transcript.drafts import DraftKind, Projection, TimelineDraft
from base.lm.harness.session.transcript.projection import COMPACTION_MARKER, Projector
from base.lm.harness.session.transcript.record_file import (
    BLOCK_BYTES,
    MAX_BLOCK_BYTES,
    Block,
    RecordFile,
    RecordReadBudgetError,
    UnreadRows,
)

from .state import Checkpoint, NativeOpening

_ANCHOR_BYTES = 4096
_MAX_PAYLOAD_BYTES = 128 * 1024
_ITEMS_PER_ROW = 1_000_000
_FLAGGED = ("status:", "error:")


def _anchor(path: Path, offset: int) -> str:
    with path.open("rb") as stream:
        size = min(offset, _ANCHOR_BYTES)
        _ = stream.seek(offset - size)
        return sha256(stream.read(size)).hexdigest()


def _payload(draft: TimelineDraft) -> str:
    text = draft.payload
    if draft.kind is DraftKind.TOOL_CALL:
        text = (
            json.dumps(draft.tool_input, ensure_ascii=False)
            if draft.tool_input
            else (draft.tool_name or "")
        )
    elif draft.kind is DraftKind.SYSTEM_NOTE and draft.source and not text.startswith(_FLAGGED):
        text = f"status:{text}"
    raw = text.encode()
    if len(raw) > _MAX_PAYLOAD_BYTES:
        return raw[:_MAX_PAYLOAD_BYTES].decode(errors="ignore") + "\n[Provider record excerpt]"
    return text


def _note_metadata(
    draft: TimelineDraft, subagent_sender: str | None
) -> tuple[str | None, str | None, str | None]:
    if draft.kind is not DraftKind.SYSTEM_NOTE:
        return None, None, draft.tool_name or draft.source
    if draft.source == HarnessCause.BACKGROUND_TASK.value:
        if subagent_sender is not None:
            return "subagent_message", Harness.ANTIGRAVITY.value, f"subagent:{subagent_sender}"
        return "background_task", Harness.ANTIGRAVITY.value, draft.source
    if draft.source == HarnessCause.SCHEDULED_WAKE.value:
        return "scheduled_wake", Harness.ANTIGRAVITY.value, draft.source
    if draft.payload == COMPACTION_MARKER:
        return "compact_summary", Harness.ANTIGRAVITY.value, draft.source
    return None, None, draft.source


def _item(draft: TimelineDraft, *, subagent_sender: str | None = None) -> BridgeProjection:
    slot = draft.order.sub * 1000 + draft.slot
    if slot >= _ITEMS_PER_ROW:
        raise ValueError("The provider record row has too many items")
    position = draft.order.seq * _ITEMS_PER_ROW + slot + 1
    item_id = f"h{draft.order.seq}.{draft.order.sub}.{draft.slot}"
    note_type, note_harness, source = _note_metadata(draft, subagent_sender)
    return BridgeProjection(
        provider_turn_id=draft.turn or "native-initial",
        provider_item_id=item_id,
        position=position,
        item=TimelineItem(
            item_id=item_id,
            kind=draft.kind.value,
            note_type=note_type,
            note_harness=note_harness,
            payload=_payload(draft),
            created_at=draft.at,
            source=source,
            user_facing=draft.kind in (DraftKind.USER_MESSAGE, DraftKind.ASSISTANT_MESSAGE),
        ),
    )


def _file_id(stat: stat_result) -> str:
    return f"{stat.st_dev}:{stat.st_ino}"


def _changed(before: stat_result, after: stat_result) -> bool:
    return (_file_id(before), before.st_size, before.st_mtime_ns) != (
        _file_id(after),
        after.st_size,
        after.st_mtime_ns,
    )


def _render_projection(
    block: Block, projection: Projection
) -> tuple[list[BridgeProjection], list[NativeOpening]]:
    senders = {
        row.offset: sender
        for row in block.rows
        if (sender := system_message_subagent(row)) is not None
    }
    projected = [
        _item(draft, subagent_sender=senders.get(draft.order.seq)) for draft in projection.drafts
    ]
    inputs = {row.offset: key for row in block.rows if (key := desktop_input_id(row)) is not None}
    openings = [
        NativeOpening(key, item.provider_turn_id)
        for draft, item in zip(projection.drafts, projected, strict=True)
        if draft.kind is DraftKind.USER_MESSAGE and (key := inputs.get(draft.order.seq)) is not None
    ]
    return projected, openings


@dataclass(slots=True)
class AntigravityRecord:
    path: Path
    offset: int = field(default=0, init=False)
    parser: EntryParser = field(default_factory=lambda: EntryParser(UnreadRows()), init=False)
    projector: Projector = field(default_factory=Projector, init=False)

    def reset(self) -> None:
        self.offset = 0
        self.parser = EntryParser(UnreadRows())
        self.projector = Projector()

    def _block(self, bound: int) -> Block:
        record = RecordFile(self.path)
        width = min(BLOCK_BYTES, bound - self.offset)
        block = record.rows_forward(self.offset, width)
        if block.end == self.offset and bound > self.offset + width:
            block = record.rows_forward(self.offset, min(MAX_BLOCK_BYTES, bound - self.offset))
        if block.end == self.offset and bound - self.offset >= MAX_BLOCK_BYTES:
            raise RecordReadBudgetError("An Antigravity transcript row exceeds the read limit")
        return block

    def _needs_reset(self, before: stat_result, point: Checkpoint) -> bool:
        return bool(point.file_id) and (
            point.file_id != _file_id(before)
            or before.st_size < point.offset
            or _anchor(self.path, point.offset) != point.anchor
        )

    def read(
        self, point: Checkpoint
    ) -> tuple[Checkpoint, list[BridgePayload], list[NativeOpening]]:
        before = self.path.stat()
        file_id = _file_id(before)
        payloads: list[BridgePayload] = []
        if self._needs_reset(before, point):
            self.reset()
            point = replace(point, offset=0)
            payloads.append(BridgeProjectionReset())
        warming = self.offset < point.offset
        bound = point.offset if warming else before.st_size
        block = self._block(bound)
        anchor = _anchor(self.path, block.end)
        if _changed(before, self.path.stat()):
            # The next scan reads the changed source from the last durable row boundary.
            return point if not payloads else replace(point, file_id="", anchor=""), payloads, []
        projection = self.projector.feed(
            self.parser.entries(block.rows), release_held=block.end == bound
        )
        self.offset = block.end
        if warming:
            return point, [], []
        projected, openings = _render_projection(block, projection)
        payloads.extend(projected)
        return replace(point, offset=block.end, file_id=file_id, anchor=anchor), payloads, openings
