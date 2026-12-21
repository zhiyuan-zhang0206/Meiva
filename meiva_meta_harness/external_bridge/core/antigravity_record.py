"""Project the selected Cascade's complete transcript rows at the Bridge boundary."""

import base64
import json
import logging
import os
import stat as stat_mod
from dataclasses import dataclass, field, replace
from hashlib import sha256
from io import BytesIO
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
from base.api_contracts.runtime_event import ImageDimensions
from base.host.boundary.image_probe import verified_image_dimensions
from base.host.boundary.json_values import is_object_dict, is_object_list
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
    FileRow,
    RecordFile,
    RecordReadBudgetError,
    UnreadRows,
)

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


def _render_projection(
    block: Block,
    projection: Projection,
    *,
    media_root: Path | None = None,
) -> tuple[list[BridgeProjection], list[NativeOpening]]:
    senders = {
        row.offset: sender
        for row in block.rows
        if (sender := system_message_subagent(row)) is not None
    }
    media_rows = {
        row.offset: row
        for row in block.rows
        if row.row.get("type") == "USER_INPUT" and is_object_list(row.row.get("media"))
    }
    projected = [
        _item(
            draft,
            subagent_sender=senders.get(draft.order.seq),
            source_row=media_rows.get(draft.order.seq),
            media_root=media_root,
        )
        for draft in projection.drafts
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
    media_root: Path | None = None
    offset: int = field(default=0, init=False)
    parser: EntryParser = field(default_factory=lambda: EntryParser(UnreadRows()), init=False)
    projector: Projector = field(default_factory=Projector, init=False)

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
            _ = self.projector.feed(
                self.parser.entries(block.rows), release_held=block.end == point.offset
            )
            self.offset = block.end
        bound = before.st_size
        block = self._block(bound)
        anchor = _anchor(self.path, block.end)
        if _changed(before, self.path.stat()):
            # The next scan reads the changed source from the last durable row boundary.
            return point if not payloads else replace(point, file_id="", anchor=""), payloads, []
        projection = self.projector.feed(
            self.parser.entries(block.rows), release_held=block.end == bound
        )
        self.offset = block.end
        projected, openings = _render_projection(
            block, projection, media_root=self._effective_media_root()
        )
        payloads.extend(projected)
        return replace(point, offset=block.end, file_id=file_id, anchor=anchor), payloads, openings
