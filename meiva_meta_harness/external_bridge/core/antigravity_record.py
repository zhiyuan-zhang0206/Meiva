"""Project the selected Cascade's complete transcript rows at the Bridge boundary."""

import base64
import json
import logging
import math
import os
import stat as stat_mod
from collections import defaultdict
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from os import stat_result
from pathlib import Path

from base.api_contracts.agent_contract import Harness
from base.api_contracts.external_bridge.wire import (
    MAX_BRIDGE_BACKGROUND_ITEMS,
    BridgeBackgroundItem,
    BridgePayload,
    BridgeProjection,
    BridgeProjectionReset,
    BridgeUsage,
)
from base.api_contracts.harness.arp.events import HarnessCause, ToolUse
from base.api_contracts.harness.arp.events import ToolResult as ArpToolResult
from base.api_contracts.harness.values import TimelineItem
from base.api_contracts.runtime_event import ImageDimensions
from base.host.boundary.image_probe import verified_image_dimensions
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.antigravity import BackgroundState
from base.lm.harness.antigravity.config import split_antigravity_model_effort
from base.lm.harness.antigravity.mapping import BackgroundNotice
from base.lm.harness.antigravity.rpc import AgySubagentInfo
from base.lm.harness.antigravity.transcript.window import EntryParser
from base.lm.harness.session import describe
from base.lm.harness.session.transcript import stamp_of
from base.lm.harness.session.transcript.drafts import DraftKind, TimelineDraft
from base.lm.harness.session.transcript.entries import (
    AnyEntry,
    ToolCall,
    ToolStatus,
)
from base.lm.harness.session.transcript.entries import (
    ToolResult as EntryToolResult,
)
from base.lm.harness.session.transcript.projection import COMPACTION_MARKER, Projector
from base.lm.harness.session.transcript.record_file import (
    BLOCK_BYTES,
    MAX_BLOCK_BYTES,
    Block,
    FileRow,
    RecordFile,
    RecordReadBudgetError,
    UnreadRows,
)

from .antigravity_input_hold import InputHoldBuffer, ReadyDraft
from .state import Checkpoint, NativeOpening

_log = logging.getLogger(__name__)
_ANCHOR_BYTES = 4096
_MAX_PAYLOAD_BYTES = 128 * 1024
_ITEMS_PER_ROW = 1_000_000
_FLAGGED = ("status:", "error:")
_ALLOWED_IMAGE_MIMES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
_MAX_SOURCE_IMAGE_BYTES = 16 * 1024 * 1024
# Keep inline user-image data URIs well below the browser SSE MAX_FRAME_BYTES (256 KiB).
_MAX_SSE_IMAGE_B64_BYTES = 220 * 1024
_MAX_INLINE_MESSAGE_BYTES = 160 * 1024
_MIN_INLINE_IMAGE_BYTES = 16 * 1024
_WEBP_QUALITIES = (82, 72, 60, 48)
_MAX_EDGES = (None, 1600, 1280, 960, 640)
_BACKGROUND_LABEL_LIMIT = 120
_FAILED_TOOL_STATUSES = frozenset({ToolStatus.ERROR, ToolStatus.DENIED, ToolStatus.ABORTED})


def _new_background_state() -> BackgroundState:
    return BackgroundState.configured(daemon_ttl_seconds=math.inf)


def _row_epoch(value: object, fallback: float) -> float:
    parsed = stamp_of(value)
    return parsed.timestamp() if parsed is not None else fallback


def _finite_epoch(value: float | None) -> float | None:
    return value if value is not None and math.isfinite(value) else None


def _subagent_label(sub: AgySubagentInfo, transcript_state: BackgroundState) -> str:
    if sub.label:
        return describe(f"{sub.label} ({sub.external_id})", limit=_BACKGROUND_LABEL_LIMIT)
    for entry in transcript_state.subagents.entries:
        if entry.conversation_id == sub.external_id:
            return describe(entry.label, limit=_BACKGROUND_LABEL_LIMIT)
    return describe(f"sub-agent ({sub.external_id})", limit=_BACKGROUND_LABEL_LIMIT)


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


def _read_media_file(path: Path, *, media_root: Path | None) -> bytes | None:
    if not path.is_absolute():
        return None
    if media_root is not None:
        resolved = path.resolve(strict=True)
        root = media_root.resolve(strict=True)
        if not resolved.is_relative_to(root):
            _log.debug("Ignoring Antigravity media outside Cascade directory: %s", path.name)
            return None
        target = resolved
    else:
        target = path
    fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat_mod.S_ISREG(info.st_mode) or info.st_size <= 0:
            return None
        if info.st_size > _MAX_SOURCE_IMAGE_BYTES:
            _log.debug(
                "Skipping oversized Antigravity media file: %s (%d B)", path.name, info.st_size
            )
            return None
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            data = stream.read(_MAX_SOURCE_IMAGE_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if not data or len(data) > _MAX_SOURCE_IMAGE_BYTES:
        return None
    return data


def _fit_inline_webp(raw: bytes, *, max_bytes: int) -> tuple[bytes, tuple[int, int]] | None:
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(BytesIO(raw)) as opened:
            image = ImageOps.exif_transpose(opened)
            has_alpha = image.mode in ("RGBA", "LA") or (
                image.mode == "P" and "transparency" in image.info
            )
            converted = image.convert("RGBA" if has_alpha else "RGB")
    except (Image.DecompressionBombError, OSError, UnidentifiedImageError, ValueError):
        return None
    for edge in _MAX_EDGES:
        if edge is not None and max(converted.size) > edge:
            candidate = converted.copy()
            candidate.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        else:
            candidate = converted
        for quality in _WEBP_QUALITIES:
            buf = BytesIO()
            candidate.save(buf, format="WEBP", quality=quality, method=4)
            encoded = buf.getvalue()
            if len(encoded) <= max_bytes:
                return encoded, candidate.size
    return None


def _inline_image_entry(
    raw: bytes,
    mime_type: str,
    *,
    per_image_budget: int,
    remaining_budget: int,
) -> tuple[str, ImageDimensions, int] | None:
    dims = verified_image_dimensions(raw, expected_mime=mime_type)
    if dims is None:
        return None
    limit = min(per_image_budget, remaining_budget)
    if limit <= 0:
        return None
    if len(raw) <= limit:
        data_uri = f"data:{mime_type};base64,{base64.b64encode(raw).decode('ascii')}"
        return data_uri, ImageDimensions(width=dims[0], height=dims[1]), len(raw)
    fitted = _fit_inline_webp(raw, max_bytes=limit)
    if fitted is None:
        return None
    encoded, out_dims = fitted
    data_uri = f"data:image/webp;base64,{base64.b64encode(encoded).decode('ascii')}"
    return data_uri, ImageDimensions(width=out_dims[0], height=out_dims[1]), len(encoded)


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
        if isinstance(mime, str) and mime in _ALLOWED_IMAGE_MIMES and isinstance(uri, str) and uri:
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
        raw = _read_media_file(path, media_root=media_root)
        if raw is None:
            return None
        packed = _inline_image_entry(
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
    max_raw = min(
        _MAX_INLINE_MESSAGE_BYTES, max(0, (_MAX_SSE_IMAGE_B64_BYTES - text_bytes) * 3 // 4)
    )
    per_image = max(_MIN_INLINE_IMAGE_BYTES, max_raw // len(entries))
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
    subagent_sender: str | None = None,
    source_row: FileRow | None = None,
    media_root: Path | None = None,
) -> BridgeProjection:
    slot = draft.order.sub * 1000 + draft.slot
    if slot >= _ITEMS_PER_ROW:
        raise ValueError("The provider record row has too many items")
    position = draft.order.seq * _ITEMS_PER_ROW + slot + 1
    item_id = f"h{draft.order.seq}.{draft.order.sub}.{draft.slot}"
    note_type, note_harness, source = _note_metadata(draft, subagent_sender)
    payload = _payload(draft)
    started_at, ended_at = _work_timing(draft, source_row)
    images, image_dimensions = (
        _user_input_media(source_row, media_root=media_root, text_bytes=len(payload.encode()))
        if draft.kind is DraftKind.USER_MESSAGE
        else (None, None)
    )
    return BridgeProjection(
        provider_turn_id=draft.turn or "native-initial",
        provider_item_id=item_id,
        position=position,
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


def _render_draft(
    draft: TimelineDraft,
    *,
    subagent_sender: str | None = None,
    source_row: FileRow | None = None,
    desktop_key: str | None = None,
    media_root: Path | None = None,
) -> tuple[BridgeProjection, NativeOpening | None]:
    projected = _item(
        draft,
        subagent_sender=subagent_sender,
        source_row=source_row,
        media_root=media_root,
    )
    opening = (
        NativeOpening(desktop_key, projected.provider_turn_id)
        if draft.kind is DraftKind.USER_MESSAGE and desktop_key is not None
        else None
    )
    return projected, opening


def _tool_event(entry: AnyEntry) -> ToolUse | ArpToolResult | None:
    if isinstance(entry, ToolCall):
        return ToolUse(
            turn_id=entry.turn or "",
            tool_use_id=entry.call_id,
            name=entry.name,
            tool_input=dict(entry.tool_input),
        )
    if isinstance(entry, EntryToolResult):
        return ArpToolResult(
            turn_id=entry.turn or "",
            tool_use_id=entry.call_id,
            is_error=entry.status in _FAILED_TOOL_STATUSES,
            content=entry.content,
        )
    return None


def _step_background_row(
    background: BackgroundState,
    row: FileRow,
    row_entries: Sequence[AnyEntry],
    *,
    ts: float,
    on_background: Callable[[BackgroundState, float], None] | None,
) -> BackgroundState:
    row_type, row_status = row.row.get("type"), row.row.get("status")
    if row_type == "USER_INPUT" and row_status == "DONE":
        background = background.with_schedules(
            background.schedules.on_input(
                "", monotonic_now=ts, prior_timers=background.schedules.timer_ids
            )
        )
    for entry in row_entries:
        event = _tool_event(entry)
        if event is None:
            continue
        background, _, _ = background.observe_tool(event, now=ts, mono=ts)
        if on_background is not None:
            on_background(background, ts)
    if (
        row_type == "PLANNER_RESPONSE"
        and row_status == "DONE"
        and row.row.get("tool_calls", []) == []
    ):
        background = background.with_schedules(
            background.schedules.finish_turn("", now=ts, monotonic_now=ts, cancelled=False)
        )
    if row_type == "SYSTEM_MESSAGE" and row_status == "DONE":
        notice = BackgroundNotice.from_record(dict(row.row), row.offset)
        if notice is not None:
            background = background.with_schedules(
                background.schedules.on_wakeup("", monotonic_now=ts)
            )
            background, _, _ = background.observe_notice(
                notice.sender,
                notice.prompt,
                now=ts,
                row_index=row.offset,
                timer_prompt=notice.prompt,
            )
            if on_background is not None:
                on_background(background, ts)
    return background


def _advance_background_rows(
    background: BackgroundState,
    rows: Sequence[FileRow],
    entries: Sequence[AnyEntry],
    *,
    fallback_ts: float,
    on_background: Callable[[BackgroundState, float], None] | None = None,
) -> tuple[BackgroundState, float]:
    by_row: dict[int, list[AnyEntry]] = defaultdict(list)
    for entry in entries:
        by_row[entry.order.seq].append(entry)
    last_ts = fallback_ts
    for row in rows:
        ts = _row_epoch(row.row.get("created_at"), fallback_ts)
        last_ts = max(last_ts, ts)
        background = _step_background_row(
            background, row, by_row.get(row.offset, ()), ts=ts, on_background=on_background
        )
    return background, last_ts


def _read_block_at(path: Path, offset: int, bound: int) -> Block:
    record = RecordFile(path)
    width = min(BLOCK_BYTES, bound - offset)
    block = record.rows_forward(offset, width)
    if block.end == offset and bound > offset + width:
        block = record.rows_forward(offset, min(MAX_BLOCK_BYTES, bound - offset))
    if block.end == offset and bound - offset >= MAX_BLOCK_BYTES:
        raise RecordReadBudgetError("An Antigravity transcript row exceeds the read limit")
    return block


@dataclass(slots=True)
class _DescendantTranscriptState:
    file_id: str
    size: int
    mtime_ns: int
    offset: int
    parser: EntryParser
    background: BackgroundState
    last_row_ts: float


@dataclass(slots=True)
class DescendantTranscriptTracker:
    """Incrementally track schedules and detached commands in descendant transcripts."""

    _entries: dict[str, _DescendantTranscriptState] = field(default_factory=dict, init=False)

    def clear(self) -> None:
        self._entries.clear()

    def prune(self, keep_ids: Collection[str]) -> None:
        keep = set(keep_ids)
        if not keep:
            self._entries.clear()
            return
        stale = [cid for cid in self._entries if cid not in keep]
        for cid in stale:
            del self._entries[cid]

    def probe(self, cascade_id: str, path: Path, *, now: float | None = None) -> tuple[bool, bool]:
        try:
            info = path.stat()
        except OSError:
            _ = self._entries.pop(cascade_id, None)
            return False, False
        file_id = _file_id(info)
        cached = self._entries.get(cascade_id)
        if (
            cached is not None
            and cached.file_id == file_id
            and cached.size == info.st_size
            and cached.mtime_ns == info.st_mtime_ns
        ):
            return self._flags(cached, now=now)
        state = self._sync(cascade_id, path, info, file_id, cached, now=now)
        if state is None:
            return self._flags(cached, now=now) if cached is not None else (False, False)
        self._entries[cascade_id] = state
        return self._flags(state, now=now)

    def _sync(
        self,
        cascade_id: str,
        path: Path,
        info: stat_result,
        file_id: str,
        cached: _DescendantTranscriptState | None,
        *,
        now: float | None,
    ) -> _DescendantTranscriptState | None:
        same_append = (
            cached is not None
            and cached.file_id == file_id
            and info.st_size > cached.size
            and info.st_size >= cached.offset
        )
        if same_append and cached is not None:
            offset = cached.offset
            parser = cached.parser
            background = cached.background
            last_row_ts = cached.last_row_ts
        else:
            offset = 0
            parser = EntryParser(UnreadRows())
            background = _new_background_state()
            last_row_ts = 0.0
        fallback = now if now is not None else last_row_ts
        try:
            while offset < info.st_size:
                block = _read_block_at(path, offset, info.st_size)
                if block.end == offset:
                    break
                entries = parser.entries(block.rows)
                background, last_row_ts = _advance_background_rows(
                    background,
                    block.rows,
                    entries,
                    fallback_ts=fallback if last_row_ts == 0.0 else last_row_ts,
                )
                offset = block.end
        except (OSError, RecordReadBudgetError, ValueError) as error:
            _log.debug(
                "Descendant transcript scan failed for %s (%s)", cascade_id, type(error).__name__
            )
            return None
        return _DescendantTranscriptState(
            file_id=file_id,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            offset=offset,
            parser=parser,
            background=background,
            last_row_ts=last_row_ts,
        )

    @staticmethod
    def _flags(state: _DescendantTranscriptState, *, now: float | None) -> tuple[bool, bool]:
        eval_now = now if now is not None else state.last_row_ts
        schedules = state.background.schedules
        has_schedule = bool(schedules.pending_at(eval_now)) or any(
            timer.armed and timer.due_monotonic + schedules.reply_wait_seconds > eval_now
            for timer in schedules.timers
        )
        has_background = bool(state.background.commands.pending_at(eval_now))
        return has_schedule, has_background


def _usage_occurred_at(raw_created: object, fallback_ts: float) -> str:
    parsed = stamp_of(raw_created)
    if parsed is not None:
        return parsed.astimezone(UTC).isoformat()
    if math.isfinite(fallback_ts) and fallback_ts > 0:
        return datetime.fromtimestamp(fallback_ts, tz=UTC).isoformat()
    raise ValueError("PLANNER_RESPONSE row with token usage is missing a timestamp")


def _nonneg_int_or_zero(value: object) -> int:
    return value if type(value) is int and value > 0 else 0


def _opt_nonneg_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


@dataclass(slots=True)
class AntigravityRecord:
    path: Path
    session_id: str
    media_root: Path | None = None
    clock: Callable[[], float] | None = None
    offset: int = field(default=0, init=False)
    parser: EntryParser = field(default_factory=lambda: EntryParser(UnreadRows()), init=False)
    projector: Projector = field(default_factory=Projector, init=False)
    background: BackgroundState = field(default_factory=_new_background_state, init=False)
    _command_starts: dict[str, float] = field(default_factory=dict, init=False)
    _last_row_ts: float = field(default=0.0, init=False)
    last_raw_model: str | None = field(default=None, init=False)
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
        self.parser = EntryParser(UnreadRows())
        self.projector = Projector()
        self.background = _new_background_state()
        self._command_starts.clear()
        self._last_row_ts = 0.0
        self.last_raw_model = None
        self.last_model = None
        self.last_effort = None
        self._held_inputs.clear()

    def _observe_planner_rows(
        self, rows: Sequence[FileRow], *, emit_usage_from: int
    ) -> list[BridgeUsage]:
        emitted: list[BridgeUsage] = []
        fallback = self.clock() if self.clock is not None else self._last_row_ts
        for row in rows:
            data = row.row
            if data.get("type") != "PLANNER_RESPONSE" or data.get("status") != "DONE":
                continue
            raw_model_obj = data.get("model")
            raw_model = (
                raw_model_obj.strip()
                if isinstance(raw_model_obj, str) and raw_model_obj.strip()
                else None
            )
            if raw_model is not None:
                self.last_raw_model = raw_model
                base_model, effort = split_antigravity_model_effort(raw_model)
                self.last_model = base_model
                self.last_effort = effort
            if row.offset < emit_usage_from:
                continue
            if (
                type(data.get("input_tokens")) is not int
                or type(data.get("output_tokens")) is not int
            ):
                continue
            cache_read = _opt_nonneg_int(data.get("cache_read_tokens"))
            input_tokens = _nonneg_int_or_zero(data.get("input_tokens")) + (cache_read or 0)
            output_tokens = _nonneg_int_or_zero(data.get("output_tokens"))
            reasoning_tokens = _nonneg_int_or_zero(data.get("thinking_tokens"))
            emitted.append(
                BridgeUsage(
                    call_id=f"agy:{self.session_id}:{row.offset}",
                    occurred_at=_usage_occurred_at(
                        data.get("created_at"), self._last_row_ts or fallback
                    ),
                    model=raw_model or self.last_raw_model,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_read_tokens=cache_read,
                    reasoning_tokens=reasoning_tokens,
                    has_tokens=True,
                )
            )
        return emitted

    def _record_command_starts(self, background: BackgroundState, ts: float) -> None:
        for cmd in background.commands.commands:
            _ = self._command_starts.setdefault(cmd.task_id, ts)

    def _observe_background(self, rows: Sequence[FileRow], entries: Sequence[AnyEntry]) -> None:
        fallback = self.clock() if self.clock is not None else self._last_row_ts
        self.background, self._last_row_ts = _advance_background_rows(
            self.background,
            rows,
            entries,
            fallback_ts=fallback,
            on_background=self._record_command_starts,
        )
        active_ids = {cmd.task_id for cmd in self.background.commands.commands}
        if len(self._command_starts) != len(active_ids):
            self._command_starts = {
                tid: start for tid, start in self._command_starts.items() if tid in active_ids
            }

    def background_items(
        self,
        *,
        now: float,
        active_subagents: Sequence[AgySubagentInfo] = (),
    ) -> tuple[BridgeBackgroundItem, ...]:
        items: list[BridgeBackgroundItem] = []
        for sched in self.background.schedules.pending_at(now):
            items.append(
                BridgeBackgroundItem(
                    kind=sched.kind.value,
                    description=describe(sched.description, limit=_BACKGROUND_LABEL_LIMIT),
                    until=_finite_epoch(sched.until),
                    item_id=sched.item_id,
                    started_at=_finite_epoch(sched.started_at),
                    scheduled_at=_finite_epoch(sched.scheduled_at),
                    working=sched.working,
                    has_live_schedule=sched.has_live_schedule,
                    has_live_background=sched.has_live_background,
                    active_descendants_count=max(0, sched.active_descendants_count),
                )
            )
        for sub in active_subagents:
            desc_count = max(0, sub.active_descendants_count, sub.active_workers_count)
            if not (
                sub.running
                or sub.working
                or sub.has_live_schedule
                or sub.has_live_background
                or desc_count > 0
            ):
                continue
            started = stamp_of(sub.started_at) if sub.started_at else None
            items.append(
                BridgeBackgroundItem(
                    kind="agent",
                    description=_subagent_label(sub, self.background),
                    until=None,
                    item_id=sub.external_id,
                    started_at=started.timestamp() if started is not None else None,
                    active_workers_count=desc_count,
                    working=sub.working,
                    has_live_schedule=sub.has_live_schedule,
                    has_live_background=sub.has_live_background,
                    active_descendants_count=desc_count,
                )
            )
        for cmd in self.background.commands.pending_at(now):
            items.append(
                BridgeBackgroundItem(
                    kind=cmd.kind.value,
                    description=describe(cmd.description, limit=_BACKGROUND_LABEL_LIMIT),
                    until=_finite_epoch(cmd.until),
                    item_id=cmd.item_id,
                    started_at=self._command_starts.get(cmd.item_id) if cmd.item_id else None,
                    working=cmd.working,
                    has_live_schedule=cmd.has_live_schedule,
                    has_live_background=cmd.has_live_background,
                    active_descendants_count=max(0, cmd.active_descendants_count),
                )
            )
        return tuple(items[:MAX_BRIDGE_BACKGROUND_ITEMS])

    def _block(self, bound: int) -> Block:
        return _read_block_at(self.path, self.offset, bound)

    def _needs_reset(self, before: stat_result, point: Checkpoint) -> bool:
        return bool(point.file_id) and (
            point.file_id != _file_id(before)
            or before.st_size < point.offset
            or _anchor(self.path, point.offset) != point.anchor
        )

    def _render_ready(
        self, ready: Sequence[ReadyDraft], *, media_root: Path | None
    ) -> tuple[list[BridgeProjection], list[NativeOpening]]:
        projected: list[BridgeProjection] = []
        openings: list[NativeOpening] = []
        for entry in ready:
            item, opening = _render_draft(
                entry.draft,
                subagent_sender=entry.subagent_sender,
                source_row=entry.source_row,
                desktop_key=entry.desktop_key,
                media_root=media_root,
            )
            projected.append(item)
            if opening is not None:
                openings.append(opening)
        return projected, openings

    def read(
        self,
        point: Checkpoint,
        *,
        live_planner_step: int | None = None,
    ) -> tuple[Checkpoint, list[BridgePayload], list[NativeOpening]]:
        before = self.path.stat()
        file_id = _file_id(before)
        payloads: list[BridgePayload] = []
        if self._needs_reset(before, point):
            self.reset()
            point = replace(point, offset=0, usage_offset=0)
            payloads.append(BridgeProjectionReset())
        if point.usage_offset < 0 or point.usage_offset > point.offset:
            raise ValueError("Bridge usage checkpoint is outside the transcript checkpoint")
        # Advance locally through already-checkpointed bytes in one pass instead of one tick per block.
        while self.offset < point.offset:
            block = self._block(point.offset)
            if _changed(before, self.path.stat()):
                return (
                    point if not payloads else replace(point, file_id="", anchor=""),
                    payloads,
                    [],
                )
            if block.end == self.offset:
                return point, [], []
            entries = self.parser.entries(block.rows)
            self._observe_background(block.rows, entries)
            payloads.extend(
                self._observe_planner_rows(block.rows, emit_usage_from=point.usage_offset)
            )
            projection = self.projector.feed(entries, release_held=block.end == point.offset)
            _ = self._held_inputs.consume_block(block, projection, emit=False)
            self.offset = block.end
        bound = before.st_size
        block = self._block(bound)
        anchor = _anchor(self.path, block.end)
        if _changed(before, self.path.stat()):
            # The next scan reads the changed source from the last durable row boundary.
            return point if not payloads else replace(point, file_id="", anchor=""), payloads, []
        entries = self.parser.entries(block.rows)
        self._observe_background(block.rows, entries)
        usage_payloads = self._observe_planner_rows(block.rows, emit_usage_from=point.usage_offset)
        projection = self.projector.feed(entries, release_held=block.end == bound)
        self.offset = block.end
        ready = self._held_inputs.consume_block(block, projection, emit=True)
        ready.extend(self._held_inputs.drain_live_planner(live_planner_step))
        projected, openings = self._render_ready(ready, media_root=self._effective_media_root())
        payloads.extend(usage_payloads)
        payloads.extend(projected)
        return (
            replace(
                point,
                offset=block.end,
                file_id=file_id,
                anchor=anchor,
                usage_offset=block.end,
            ),
            payloads,
            openings,
        )
