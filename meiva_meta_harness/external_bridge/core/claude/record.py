"""Project one Claude Code JSONL transcript at the External Bridge boundary."""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from os import stat_result
from pathlib import Path
from typing import Literal

from base.api_contracts.agent_contract import Harness
from base.api_contracts.external_bridge.wire import (
    BridgeBackgroundItem,
    BridgePayload,
    BridgeProjection,
    BridgeProjectionReset,
    BridgeUsage,
)
from base.api_contracts.harness.arp.events import HarnessCause
from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.peer import peer_message
from base.lm.harness.claude.transcript.parse import ParseState, parse_row
from base.lm.harness.session.transcript import stamp_of
from base.lm.harness.session.transcript.drafts import DraftKind, TimelineDraft
from base.lm.harness.session.transcript.entries import AnyEntry, HumanInput
from base.lm.harness.session.transcript.projection import COMPACTION_MARKER, Projector
from base.lm.harness.session.transcript.record_file import (
    BLOCK_BYTES,
    MAX_BLOCK_BYTES,
    Block,
    FileRow,
    RecordFile,
    RecordReadBudgetError,
)
from base.lm.pricing.cache_writes import cache_write_tokens, default_write_ttl

from ..inline_media import ALLOWED_IMAGE_MIMES, pack_inline_refs
from ..state import Checkpoint, NativeOpening
from .input_hold import ClaudeInputHoldBuffer, ClaudeReadyDraft, row_wire_id
from .liveness import ClaudeLivenessTracker
from .runner import validate_claude_effort

_log = logging.getLogger(__name__)
BRIDGE_SENDER = "Meiva"
_ANCHOR_BYTES = 4096
_MAX_PAYLOAD_BYTES = 128 * 1024
_ITEMS_PER_ROW = 1_000_000
_MAX_SEEN_USAGE_IDS = 4096
_MAX_CALL_TIMESTAMPS = 4096
_SYNTHETIC_MODEL = "<synthetic>"


def _file_id(stat: stat_result) -> str:
    return f"{stat.st_dev}:{stat.st_ino}"


def _changed(before: stat_result, after: stat_result) -> bool:
    return (_file_id(before), before.st_size, before.st_mtime_ns) != (
        _file_id(after),
        after.st_size,
        after.st_mtime_ns,
    )


def _anchor(path: Path, offset: int) -> str:
    with path.open("rb") as stream:
        size = min(offset, _ANCHOR_BYTES)
        _ = stream.seek(offset - size)
        return sha256(stream.read(size)).hexdigest()


def _nonneg_int_or_zero(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


def _opt_nonneg_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _nonempty_str(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _iso_utc(stamp: datetime | None) -> str | None:
    return stamp.astimezone(UTC).isoformat() if stamp is not None else None


def _usage_occurred_at(raw_ts: object, fallback_ts: float) -> str:
    parsed = stamp_of(raw_ts)
    if parsed is not None:
        return parsed.astimezone(UTC).isoformat()
    if math.isfinite(fallback_ts) and fallback_ts > 0:
        return datetime.fromtimestamp(fallback_ts, tz=UTC).isoformat()
    return datetime.fromtimestamp(0, tz=UTC).isoformat()


def _row_epoch(value: object, fallback: float) -> float:
    parsed = stamp_of(value)
    return parsed.timestamp() if parsed is not None else fallback


def _payload(draft: TimelineDraft) -> str:
    text = draft.payload
    if draft.kind is DraftKind.TOOL_CALL:
        text = (
            json.dumps(draft.tool_input, ensure_ascii=False)
            if draft.tool_input
            else (draft.tool_name or "")
        )
    raw = text.encode()
    if len(raw) > _MAX_PAYLOAD_BYTES:
        return raw[:_MAX_PAYLOAD_BYTES].decode(errors="ignore") + "\n[Provider record excerpt]"
    return text


def _image_blocks_from_content(content: object) -> list[tuple[Literal["url", "local_path"], str]]:
    if not is_object_list(content):
        return []
    refs: list[tuple[Literal["url", "local_path"], str]] = []
    for block in content:
        if not is_object_dict(block) or block.get("type") != "image":
            continue
        source = block.get("source")
        if not is_object_dict(source) or source.get("type") != "base64":
            continue
        media_type = _nonempty_str(source.get("media_type"))
        data = _nonempty_str(source.get("data"))
        if media_type is None or data is None:
            continue
        mime = media_type.lower()
        if mime in ALLOWED_IMAGE_MIMES:
            refs.append(("url", f"data:{mime};base64,{data}"))
    return refs


def _user_image_refs(source_row: FileRow | None) -> list[tuple[Literal["url", "local_path"], str]]:
    if source_row is None:
        return []
    raw = source_row.row
    if raw.get("type") == "user":
        message = raw.get("message")
        if is_object_dict(message):
            return _image_blocks_from_content(message.get("content"))
    if raw.get("type") == "attachment":
        attachment = raw.get("attachment")
        if is_object_dict(attachment) and attachment.get("type") == "queued_command":
            return _image_blocks_from_content(attachment.get("prompt"))
    return []


# A message this Bridge delivered to the open session is an input of the conversation; one that another
# session sent keeps its origin, and the projection decides what to show for it.
def _as_input(raw: Mapping[str, object], entries: Sequence[AnyEntry]) -> Sequence[AnyEntry]:
    peer = peer_message(raw)
    if peer is None or peer.sender != BRIDGE_SENDER:
        return entries
    return [
        replace(entry, origin=None) if isinstance(entry, HumanInput) else entry for entry in entries
    ]


def _note_metadata(draft: TimelineDraft) -> tuple[str | None, str | None, str | None]:
    if draft.kind is not DraftKind.SYSTEM_NOTE:
        return None, None, draft.tool_name or draft.source
    if draft.source == HarnessCause.BACKGROUND_TASK.value:
        return "background_task", Harness.CLAUDE_CODE.value, draft.source
    if draft.source == HarnessCause.SCHEDULED_WAKE.value:
        return "scheduled_wake", Harness.CLAUDE_CODE.value, draft.source
    if draft.payload == COMPACTION_MARKER:
        return "compact_summary", Harness.CLAUDE_CODE.value, draft.source
    return None, None, draft.source


def _remember_bounded[K, V](mapping: dict[K, V], key: K, value: V, limit: int) -> None:
    mapping[key] = value
    while len(mapping) > limit:
        del mapping[next(iter(mapping))]


def _cache_write_breakdown(usage: Mapping[str, object]) -> tuple[int, int, int]:
    total = _nonneg_int_or_zero(usage.get("cache_creation_input_tokens"))
    details = usage.get("cache_creation")
    if is_object_dict(details):
        merged: dict[str, object] = dict(details)
        if total and "cache_creation" not in merged:
            merged["cache_creation"] = total
        try:
            return cache_write_tokens(merged, default_ttl=default_write_ttl("anthropic"))
        except (TypeError, ValueError):
            _log.debug("Claude cache_creation breakdown disagreed with total; using aggregate")
    return total, 0, 0


def _thinking_tokens(usage: Mapping[str, object]) -> int:
    details = usage.get("output_tokens_details")
    if is_object_dict(details):
        return _nonneg_int_or_zero(details.get("thinking_tokens"))
    return 0


def _reasoning_timing(draft: TimelineDraft) -> tuple[str | None, str | None]:
    draft_stamp = stamp_of(draft.at)
    if draft.reasoning_ms is None or draft.reasoning_ms < 0 or draft_stamp is None:
        return _iso_utc(draft_stamp), None
    try:
        start = draft_stamp - timedelta(milliseconds=draft.reasoning_ms)
    except OverflowError:
        start = draft_stamp
    return _iso_utc(start), _iso_utc(draft_stamp)


def _read_block_at(path: Path, offset: int, bound: int) -> Block:
    record = RecordFile(path)
    width = min(BLOCK_BYTES, bound - offset)
    block = record.rows_forward(offset, width)
    if block.end == offset and bound > offset + width:
        block = record.rows_forward(offset, min(MAX_BLOCK_BYTES, bound - offset))
    if block.end == offset and bound - offset >= MAX_BLOCK_BYTES:
        raise RecordReadBudgetError("A Claude transcript row exceeds the read limit")
    return block


@dataclass(slots=True)
class ClaudeRecord:
    """Incrementally project a Claude Code JSONL transcript into Bridge payloads."""

    path: Path
    session_id: str
    clock: Callable[[], float] | None = None
    offset: int = field(default=0, init=False)
    parse_state: ParseState = field(default_factory=ParseState, init=False)
    projector: Projector = field(default_factory=Projector, init=False)
    liveness: ClaudeLivenessTracker = field(default_factory=ClaudeLivenessTracker, init=False)
    _held_inputs: ClaudeInputHoldBuffer = field(default_factory=ClaudeInputHoldBuffer, init=False)
    _call_started_at: dict[str, str] = field(default_factory=dict, init=False)
    _seen_usage_ids: dict[str, None] = field(default_factory=dict, init=False)
    _observed_wire_ids: set[str] = field(default_factory=set, init=False)
    _last_row_ts: float = field(default=0.0, init=False)
    last_model: str | None = field(default=None, init=False)
    last_effort: str | None = field(default=None, init=False)
    last_cwd: Path | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        if not self.session_id.strip():
            raise ValueError("ClaudeRecord requires a non-empty session_id")

    def subagents_dir(self) -> Path:
        return self.path.parent / self.session_id / "subagents"

    def reset(self) -> None:
        self.offset = 0
        self.parse_state = ParseState()
        self.projector = Projector()
        self.liveness.clear()
        self._held_inputs.clear()
        self._call_started_at.clear()
        self._seen_usage_ids.clear()
        self._observed_wire_ids.clear()
        self._last_row_ts = 0.0
        self.last_model = None
        self.last_effort = None
        self.last_cwd = None

    def observed_keys(self, candidate_native_keys: Sequence[str]) -> frozenset[str]:
        """Return candidate native keys whose deterministic UUIDv5 appeared in the transcript."""
        return frozenset(
            key for key in candidate_native_keys if key_uuid(key) in self._observed_wire_ids
        )

    def background_items(self, *, session_active: bool) -> tuple[BridgeBackgroundItem, ...]:
        return self.liveness.background_items(
            subagents_dir=self.subagents_dir(), session_active=session_active
        )

    def _needs_reset(self, stat: stat_result, point: Checkpoint) -> bool:
        if not point.file_id or point.offset == 0:
            return self.offset > 0
        if point.file_id != _file_id(stat) or stat.st_size < point.offset:
            return True
        return _anchor(self.path, point.offset) != point.anchor

    def _observe_cwd_and_wire(self, raw: Mapping[str, object], row: FileRow) -> None:
        if raw.get("type") == "relocated":
            relocated = _nonempty_str(raw.get("relocatedCwd"))
            if relocated is not None:
                self.last_cwd = Path(relocated)
        else:
            cwd = _nonempty_str(raw.get("cwd"))
            if cwd is not None:
                self.last_cwd = Path(cwd)
        wire_id = row_wire_id(row)
        if wire_id is not None:
            self._observed_wire_ids.add(wire_id)

    def _observe_call_started(self, raw: Mapping[str, object]) -> None:
        if raw.get("type") != "call-started":
            return
        tool_use_id = _nonempty_str(raw.get("toolUseId"))
        timestamp = _iso_utc(stamp_of(raw.get("timestamp")))
        if tool_use_id is not None and timestamp is not None:
            _remember_bounded(self._call_started_at, tool_use_id, timestamp, _MAX_CALL_TIMESTAMPS)

    def _build_usage_event(
        self,
        raw: Mapping[str, object],
        message: Mapping[str, object],
        model: str | None,
    ) -> BridgeUsage | None:
        message_id = _nonempty_str(message.get("id"))
        usage = message.get("usage")
        if message_id is None or not is_object_dict(usage) or message_id in self._seen_usage_ids:
            return None
        if (
            type(usage.get("input_tokens")) is not int
            or type(usage.get("output_tokens")) is not int
        ):
            return None
        _remember_bounded(self._seen_usage_ids, message_id, None, _MAX_SEEN_USAGE_IDS)
        cache_read = _opt_nonneg_int(usage.get("cache_read_input_tokens"))
        cache_write_total = _nonneg_int_or_zero(usage.get("cache_creation_input_tokens"))
        cw_5m, cw_1h, _ = _cache_write_breakdown(usage)
        fallback = self.clock() if self.clock is not None else self._last_row_ts
        return BridgeUsage(
            call_id=f"claude:{self.session_id}:{message_id}",
            occurred_at=_usage_occurred_at(raw.get("timestamp"), self._last_row_ts or fallback),
            model=model or self.last_model,
            input_tokens=_nonneg_int_or_zero(usage.get("input_tokens"))
            + (cache_read or 0)
            + cache_write_total,
            output_tokens=_nonneg_int_or_zero(usage.get("output_tokens")),
            cache_read_tokens=cache_read,
            cache_write_5m=cw_5m,
            cache_write_1h=cw_1h,
            reasoning_tokens=_thinking_tokens(usage),
            has_tokens=True,
        )

    def _observe_assistant_meta_and_usage(
        self, row: FileRow, *, emit_usage_from: int
    ) -> BridgeUsage | None:
        raw = row.row
        if raw.get("type") != "assistant" or raw.get("isApiErrorMessage") is True:
            return None
        message = raw.get("message")
        if not is_object_dict(message) or message.get("model") == _SYNTHETIC_MODEL:
            return None
        model = _nonempty_str(message.get("model")) or _nonempty_str(raw.get("requestedModel"))
        if model is not None:
            self.last_model = model
        raw_effort = (
            raw.get("perTurnEffort") if raw.get("perTurnEffort") is not None else raw.get("effort")
        )
        if raw_effort is not None:
            self.last_effort = validate_claude_effort(
                raw_effort if isinstance(raw_effort, str) else None
            )
        if row.offset < emit_usage_from:
            return None
        return self._build_usage_event(raw, message, model)

    def _work_timing(self, draft: TimelineDraft) -> tuple[str | None, str | None]:
        if draft.kind is DraftKind.REASONING:
            return _reasoning_timing(draft)
        if draft.kind is DraftKind.TOOL_CALL:
            started = self._call_started_at.get(draft.tool_use_id or "") or _iso_utc(
                stamp_of(draft.at)
            )
            return started, None
        if draft.kind is DraftKind.TOOL_CALL_OUTPUT:
            end_stamp = stamp_of(draft.at)
            started_iso = self._call_started_at.get(draft.tool_use_id or "")
            start_stamp = stamp_of(started_iso) if started_iso is not None else end_stamp
            if start_stamp is not None and end_stamp is not None and end_stamp < start_stamp:
                end_stamp = None
            return _iso_utc(start_stamp), _iso_utc(end_stamp)
        return None, None

    def _render_item(
        self, ready: ClaudeReadyDraft
    ) -> tuple[BridgeProjection, NativeOpening | None]:
        draft = ready.draft
        slot = draft.order.sub * 1000 + draft.slot
        if slot >= _ITEMS_PER_ROW:
            raise ValueError("The Claude transcript row has too many items")
        position = draft.order.seq * _ITEMS_PER_ROW + slot + 1
        item_id = f"h{draft.order.seq}.{draft.order.sub}.{draft.slot}"
        note_type, note_harness, source = _note_metadata(draft)
        if draft.kind is DraftKind.USER_MESSAGE:
            source = "bridge" if ready.native_key is not None else "native"
        payload = _payload(draft)
        started_at, ended_at = self._work_timing(draft)
        images, image_dimensions = (
            pack_inline_refs(_user_image_refs(ready.source_row), text_bytes=len(payload.encode()))
            if draft.kind is DraftKind.USER_MESSAGE
            else (None, None)
        )
        turn_id = draft.turn or "native-initial"
        projection = BridgeProjection(
            provider_turn_id=turn_id,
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
        opening = (
            NativeOpening(ready.native_key, turn_id)
            if draft.kind is DraftKind.USER_MESSAGE and ready.native_key is not None
            else None
        )
        return projection, opening

    def _process_block(
        self,
        block: Block,
        *,
        emit: bool,
        emit_usage_from: int,
        release_held: bool,
        match_wire_id: Callable[[str], str | None],
    ) -> tuple[list[BridgeUsage], list[BridgeProjection], list[NativeOpening]]:
        fallback = self.clock() if self.clock is not None else self._last_row_ts
        entries: list[AnyEntry] = []
        usages: list[BridgeUsage] = []
        for row in block.rows:
            raw = row.row
            self._last_row_ts = max(self._last_row_ts, _row_epoch(raw.get("timestamp"), fallback))
            self._observe_cwd_and_wire(raw, row)
            self._observe_call_started(raw)
            self.liveness.observe_row(raw, ts=self._last_row_ts or None)
            usage = self._observe_assistant_meta_and_usage(row, emit_usage_from=emit_usage_from)
            if usage is not None:
                usages.append(usage)
            self.parse_state, row_entries = parse_row(self.parse_state, raw, line=row.offset)
            entries.extend(_as_input(raw, row_entries))
        projection = self.projector.feed(entries, release_held=release_held)
        ready_items = self._held_inputs.consume_block(
            block, projection, emit=emit, match_wire_id=match_wire_id
        )
        projected: list[BridgeProjection] = []
        openings: list[NativeOpening] = []
        if emit:
            for ready in ready_items:
                item, opening = self._render_item(ready)
                projected.append(item)
                if opening is not None:
                    openings.append(opening)
        return usages, projected, openings

    def read(
        self,
        point: Checkpoint,
        *,
        match_wire_id: Callable[[str], str | None] = lambda _wire_id: None,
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
        while self.offset < point.offset:
            block = _read_block_at(self.path, self.offset, point.offset)
            if _changed(before, self.path.stat()):
                return (
                    point if not payloads else replace(point, file_id="", anchor=""),
                    payloads,
                    [],
                )
            if block.end == self.offset:
                return point, [], []
            replay_usages, _, _ = self._process_block(
                block,
                emit=False,
                emit_usage_from=point.usage_offset,
                release_held=block.end == point.offset,
                match_wire_id=match_wire_id,
            )
            payloads.extend(replay_usages)
            self.offset = block.end
        bound = before.st_size
        block = _read_block_at(self.path, self.offset, bound)
        anchor = _anchor(self.path, block.end)
        if _changed(before, self.path.stat()):
            return point if not payloads else replace(point, file_id="", anchor=""), payloads, []
        usages, projected, openings = self._process_block(
            block,
            emit=True,
            emit_usage_from=point.usage_offset,
            release_held=block.end == bound,
            match_wire_id=match_wire_id,
        )
        self.offset = block.end
        payloads.extend(usages)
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
