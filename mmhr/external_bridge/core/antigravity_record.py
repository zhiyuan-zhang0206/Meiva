"""Project the selected Cascade's complete transcript rows at the Bridge boundary."""

import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from os import stat_result
from pathlib import Path

from base.api_contracts.harness.arp.events import HarnessCause
from base.api_contracts.harness.values import TimelineItem
from base.api_contracts.host.transport.external_bridge import (
    BridgeItemRef,
    BridgePayload,
    BridgeProjection,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.events import ImageDimensions
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.antigravity.config import split_antigravity_model_effort
from base.lm.harness.antigravity.transcript.window import EntryParser
from base.lm.harness.session.transcript import stamp_of
from base.lm.harness.session.transcript.drafts import DraftKind, TimelineDraft
from base.lm.harness.session.transcript.entries import (
    ToolStatus,
)
from base.lm.harness.session.transcript.projection import COMPACTION_MARKER, Projector
from base.lm.harness.session.transcript.record_file import (
    BLOCK_BYTES,
    MAX_BLOCK_BYTES,
    Block,
    FileRow,
    RecordFile,
    UnreadRows,
)

from .antigravity_input_hold import InputHoldBuffer, ReadyDraft
from .context_order import ContextOrder
from .inline_media import (
    ALLOWED_IMAGE_MIMES,
    inline_image_budgets,
    inline_image_entry,
    read_media_file,
)

_log = logging.getLogger(__name__)
_ANCHOR_BYTES = 4096
_MAX_PAYLOAD_BYTES = 128 * 1024
_FLAGGED = ("status:", "error:")
_BACKGROUND_LABEL_LIMIT = 120
_FAILED_TOOL_STATUSES = frozenset({ToolStatus.ERROR, ToolStatus.DENIED, ToolStatus.ABORTED})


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


def _non_image_media_label(entry: object, payload: str) -> str | None:
    if not is_object_dict(entry):
        return None
    mime = entry.get("mime_type")
    if not isinstance(mime, str) or not (
        mime.startswith(("audio/", "video/")) or mime == "application/pdf"
    ):
        return None
    uri = entry.get("uri")
    name = Path(uri).name if isinstance(uri, str) and uri else ""
    if name and name in payload:
        return None
    return f"[Attached media: {name} ({mime})]" if name else f"[Attached media: {mime}]"


def _with_non_image_media_notes(payload: str, row: FileRow | None) -> str:
    if row is None or row.row.get("type") != "USER_INPUT" or row.row.get("status") != "DONE":
        return payload
    raw_media = row.row.get("media")
    if not is_object_list(raw_media) or not raw_media:
        return payload
    notes = [
        label
        for entry in raw_media
        if (label := _non_image_media_label(entry, payload)) is not None
    ]
    if not notes:
        return payload
    joined = "\n".join(notes)
    return f"{payload}\n{joined}" if payload.strip() else joined


def _media_entries(row: FileRow | None) -> list[tuple[str, Path]]:
    if row is None or row.row.get("type") != "USER_INPUT" or row.row.get("status") != "DONE":
        return []
    raw_media = row.row.get("media")
    if not is_object_list(raw_media) or not raw_media:
        return []
    entries: list[tuple[str, Path]] = []
    for entry in raw_media:
        if not is_object_dict(entry):
            continue
        mime = entry.get("mime_type")
        uri = entry.get("uri")
        if isinstance(mime, str) and mime in ALLOWED_IMAGE_MIMES and isinstance(uri, str) and uri:
            entries.append((mime, Path(uri)))
    return entries


def _load_inline_image(
    mime: str,
    path: Path,
    *,
    media_root: Path | None,
    per_image_budget: int,
    remaining_budget: int,
) -> tuple[str, ImageDimensions, int] | None:
    try:
        raw = read_media_file(path, media_root=media_root)
        if raw is None:
            return None
        packed = inline_image_entry(
            raw, mime, per_image_budget=per_image_budget, remaining_budget=remaining_budget
        )
    except (OSError, ValueError, RuntimeError) as error:
        _log.debug("Skipping unreadable Antigravity media %s (%s)", path.name, type(error).__name__)
        return None
    if packed is None:
        _log.debug("Skipping Antigravity media that could not fit inline budget: %s", path.name)
    return packed


def _user_input_media(
    row: FileRow | None,
    *,
    media_root: Path | None,
    text_bytes: int,
) -> tuple[list[str] | None, list[ImageDimensions | None] | None]:
    entries = _media_entries(row)
    if not entries:
        return None, None
    max_raw, per_image = inline_image_budgets(len(entries), text_bytes=text_bytes)
    images: list[str] = []
    dimensions: list[ImageDimensions | None] = []
    used = 0
    for mime, path in entries:
        packed = _load_inline_image(
            mime,
            path,
            media_root=media_root,
            per_image_budget=per_image,
            remaining_budget=max_raw - used,
        )
        if packed is None:
            continue
        uri, dims, byte_count = packed
        images.append(uri)
        dimensions.append(dims)
        used += byte_count
    return (images, dimensions) if images else (None, None)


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


def _iso_utc(stamp: datetime | None) -> str | None:
    return stamp.astimezone(UTC).isoformat() if stamp is not None else None


def _reasoning_timing(draft: TimelineDraft, row_stamp_raw: object) -> tuple[str | None, str | None]:
    row_stamp = stamp_of(row_stamp_raw)
    draft_stamp = stamp_of(draft.at)
    if draft.reasoning_ms is not None and draft.reasoning_ms >= 0:
        delta = timedelta(milliseconds=draft.reasoning_ms)
        start = row_stamp
        if start is None and draft_stamp is not None:
            try:
                start = draft_stamp - delta
            except OverflowError:
                start = None
        end = draft_stamp
        if end is None and start is not None:
            try:
                end = start + delta
            except OverflowError:
                end = None
        if start is not None and end is not None and end < start:
            end = None
        return _iso_utc(start), _iso_utc(end)
    return _iso_utc(row_stamp or draft_stamp), None


def _work_timing(draft: TimelineDraft, source_row: FileRow | None) -> tuple[str | None, str | None]:
    raw_created = source_row.row.get("created_at") if source_row is not None else None
    if draft.kind is DraftKind.REASONING:
        return _reasoning_timing(draft, raw_created)
    if draft.kind is DraftKind.TOOL_CALL:
        return _iso_utc(stamp_of(raw_created) or stamp_of(draft.at)), None
    if draft.kind is DraftKind.TOOL_CALL_OUTPUT:
        end = stamp_of(draft.at)
        start = stamp_of(raw_created) or end
        if start is not None and end is not None and end < start:
            end = None
        return _iso_utc(start), _iso_utc(end)
    return None, None


def _item(
    draft: TimelineDraft,
    *,
    order: ContextOrder,
    subagent_sender: str | None = None,
    source_row: FileRow | None = None,
    media_root: Path | None = None,
    input_key: str | None = None,
) -> BridgeProjection:
    item_id = f"h{draft.order.seq}.{draft.order.sub}.{draft.slot}"
    note_type, note_harness, source = _note_metadata(draft, subagent_sender)
    payload = _payload(draft)
    if draft.kind is DraftKind.USER_MESSAGE:
        payload = _with_non_image_media_notes(payload, source_row)
    started_at, ended_at = _work_timing(draft, source_row)
    images, image_dimensions = (
        _user_input_media(source_row, media_root=media_root, text_bytes=len(payload.encode()))
        if draft.kind is DraftKind.USER_MESSAGE
        else (None, None)
    )
    turn_id = draft.turn or "native-initial"
    place = order.draft(BridgeItemRef(provider_turn_id=turn_id, provider_item_id=item_id), draft)
    return BridgeProjection(
        provider_turn_id=turn_id,
        provider_item_id=item_id,
        follows=place.follows,
        output_of=place.output_of,
        input_key=input_key if draft.kind is DraftKind.USER_MESSAGE else None,
        item=TimelineItem(
            item_id=item_id,
            kind=draft.kind.value,
            note_type=note_type,
            note_harness=note_harness,
            payload=payload,
            created_at=draft.at,
            started_at=started_at,
            ended_at=ended_at,
            source=source,
            reply_mode="bridge" if draft.kind is DraftKind.ASSISTANT_MESSAGE else None,
            images=images,
            image_dimensions=image_dimensions,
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


def _before_newer_input(block: Block, through: int) -> tuple[Block, bool]:
    """Cut the block before the first input row that ends past `through`."""
    for index, row in enumerate(block.rows):
        if row.end > through and row.row.get("type") == "USER_INPUT":
            return replace(block, rows=block.rows[:index], end=row.offset), True
    return block, False


@dataclass(frozen=True, slots=True)
class KnownInputs:
    """The message ids that the app's steps name, by step index.

    They cover every record row that ends within the first `through` bytes.
    """

    ids: Mapping[int, str] = field(default_factory=dict[int, str])
    through: int = 0


@dataclass(slots=True)
class AntigravityRecord:
    path: Path
    session_id: str
    media_root: Path | None = None
    offset: int = field(default=0, init=False)
    # The last read reached the end of the complete rows that the file then held.
    at_end: bool = field(default=False, init=False)
    _file_id: str = field(default="", init=False)
    _anchor: str = field(default="", init=False)
    parser: EntryParser = field(default_factory=lambda: EntryParser(UnreadRows()), init=False)
    projector: Projector = field(default_factory=Projector, init=False)
    _order: ContextOrder = field(default_factory=ContextOrder, init=False)
    last_model: str | None = field(default=None, init=False)
    last_effort: str | None = field(default=None, init=False)
    _held_inputs: InputHoldBuffer = field(default_factory=InputHoldBuffer, init=False)

    def __post_init__(self) -> None:
        if not self.session_id.strip():
            raise ValueError("AntigravityRecord requires a non-empty session_id")

    def _effective_media_root(self) -> Path | None:
        if self.media_root is not None:
            return self.media_root
        if (
            self.path.name == "transcript_full.jsonl"
            and len(self.path.parents) >= 3
            and self.path.parent.name == "logs"
            and self.path.parents[1].name == ".system_generated"
        ):
            return self.path.parents[2]
        return None

    def reset(self) -> None:
        self.offset = 0
        self._file_id = ""
        self._anchor = ""
        self.parser = EntryParser(UnreadRows())
        self.projector = Projector()
        self._order = ContextOrder()
        self.last_model = None
        self.last_effort = None
        self._held_inputs.clear()

    def size(self) -> int:
        """The bytes that the file holds now; zero while there is no file."""
        try:
            return self.path.stat().st_size
        except FileNotFoundError:
            return 0

    def _observe_model(self, rows: Sequence[FileRow]) -> None:
        for row in rows:
            data = row.row
            if data.get("type") != "PLANNER_RESPONSE" or data.get("status") != "DONE":
                continue
            raw_model = data.get("model")
            if isinstance(raw_model, str) and raw_model.strip():
                self.last_model, self.last_effort = split_antigravity_model_effort(
                    raw_model.strip()
                )

    def _replaced(self, stat: stat_result) -> bool:
        return bool(self._file_id) and (
            self._file_id != _file_id(stat)
            or stat.st_size < self.offset
            or _anchor(self.path, self.offset) != self._anchor
        )

    def _render_ready(
        self, ready: Sequence[ReadyDraft], *, media_root: Path | None
    ) -> list[BridgeProjection]:
        rendered: list[BridgeProjection] = []
        for entry in ready:
            item = _item(
                entry.draft,
                order=self._order,
                subagent_sender=entry.subagent_sender,
                source_row=entry.source_row,
                media_root=media_root,
                input_key=entry.desktop_key,
            )
            rendered.append(item)
        return rendered

    def read(
        self, *, inputs: KnownInputs, live_planner_step: int | None = None
    ) -> list[BridgePayload]:
        """The next block of complete rows. A replaced record is read again from the start.

        An input row newer than `inputs` stays unread, with all that follows it.
        """
        self.at_end = False
        before = self.path.stat()
        if self._replaced(before):
            self.reset()
        bound = before.st_size
        rows: list[FileRow] = []
        streamed = RecordFile(self.path).stream_rows_after(
            self.offset,
            on_row=rows.append,
            end_limit=bound,
            max_bytes=BLOCK_BYTES,
            max_row_bytes=MAX_BLOCK_BYTES,
        )
        block = Block(self.offset, streamed.end, tuple(rows), streamed.file_id)
        block, deferred = _before_newer_input(block, inputs.through)
        anchor = _anchor(self.path, block.end)
        if _changed(before, self.path.stat()):
            return []
        self.at_end = deferred or block.end in (self.offset, bound)
        entries = self.parser.entries(block.rows)
        self._observe_model(block.rows)
        projection = self.projector.feed(entries, release_held=block.end == bound)
        ready = self._held_inputs.consume_block(block, projection, inputs.ids)
        ready.extend(self._held_inputs.drain_live_planner(live_planner_step))
        payloads = self._render_ready(ready, media_root=self._effective_media_root())
        self.offset, self._file_id, self._anchor = block.end, _file_id(before), anchor
        return list(payloads)
