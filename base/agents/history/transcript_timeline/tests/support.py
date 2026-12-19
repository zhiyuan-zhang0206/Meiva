from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from base.agents.history.timeline_item import TimelineItem
from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.record.read import Window, read_window
from base.agents.messages.harness_input_key import handed_input_keys
from base.agents.messages.image_dimensions import ImageDimensions
from base.agents.messages.inbound import InboundKind, payload_browser_send_id
from base.agents.messages.inbound_images import inbound_image_dimensions, inbound_upload_files
from base.agents.messages.kwargs import NoteTag
from base.agents.messages.quote import payload_quote
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.session.transcript.record_file import RecordFile, UnreadRows

FIXTURES = Path(__file__).parents[4] / "lm/harness/claude/transcript/tests/fixtures"
POLICY = ReplyPolicy(explicit_visibility=False, delivery_mode=None)
_UUID = re.compile(r"\b([0-9a-f]{8})(-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b")
_TOOL = re.compile(r"toolu_\w+")
_HIDDEN_NOTES = frozenset(
    {
        NoteTag.LIFECYCLE_RESTART.value,
        NoteTag.LIFECYCLE_RESURRECT.value,
        NoteTag.LIFECYCLE_INTERRUPT.value,
        NoteTag.TURN_LOST.value,
    }
)
_BATCH_ID_LENGTH = 32


@dataclass(frozen=True, slots=True)
class SentRow:
    id: int
    agent_id: int
    kind: str
    source: str
    content: str
    payload: Mapping[str, object] | None
    created_at: datetime | None

    @property
    def input_keys(self) -> tuple[str, ...]:
        return handed_input_keys(self.id, self.payload)


def row_item(row: SentRow) -> TimelineItem | None:
    created = None if row.created_at is None else row.created_at.isoformat()
    if row.kind == InboundKind.CHAT.value:
        images = _image_urls(row)
        image_dimensions = _image_dimensions(row, images) if images else None
        return TimelineItem(
            item_id="pending",
            kind="inbound_chat",
            source=row.source,
            payload=row.content,
            quote=payload_quote(row.payload),
            created_at=created,
            inbound_id=row.id,
            browser_send_id=payload_browser_send_id(row.payload),
            images=images or None,
            image_dimensions=image_dimensions,
            files=inbound_upload_files(row.agent_id, row.payload),
        )
    tag = _note_tag(row)
    if tag in _HIDDEN_NOTES:
        return None
    return TimelineItem(
        item_id="pending",
        kind="system_marker",
        source=tag,
        payload=row.content,
        created_at=created,
    )


def _note_tag(row: SentRow) -> str:
    if row.kind == InboundKind.HEARTBEAT.value:
        return NoteTag.HEARTBEAT.value
    tag = row.payload.get("note_tag") if row.payload else None
    if not isinstance(tag, str):
        raise TypeError(f"system_note inbound {row.id} has no 'note_tag'")
    return tag


def _pos_int(val: object) -> int | None:
    return val if isinstance(val, int) and not isinstance(val, bool) and val > 0 else None


def _upload_entry_dimensions(raw: object) -> tuple[bool, ImageDimensions | None]:
    if not is_object_dict(raw):
        return False, None
    batch, ordinal = raw.get("batch_id"), raw.get("ordinal")
    if not (isinstance(batch, str) and len(batch) == _BATCH_ID_LENGTH and isinstance(ordinal, int)):
        return False, None
    w, h = _pos_int(raw.get("width")), _pos_int(raw.get("height"))
    return True, ImageDimensions(width=w, height=h) if w is not None and h is not None else None


def _block_has_image_url(block: object) -> bool:
    if not is_object_dict(block) or block.get("type") != "image_url":
        return False
    image = block.get("image_url")
    return is_object_dict(image) and isinstance(image.get("url"), str)


def _image_dimensions(row: SentRow, images: Sequence[str]) -> list[ImageDimensions | None] | None:
    direct = inbound_image_dimensions(row.agent_id, row.payload)
    if direct is not None and len(direct) == len(images):
        return direct
    payload = row.payload or {}
    uploads = payload.get("image_uploads")
    blocks = payload.get("content_blocks")
    dims: list[ImageDimensions | None] = [
        entry_dims
        for raw in (uploads if is_object_list(uploads) else [])
        for valid, entry_dims in (_upload_entry_dimensions(raw),)
        if valid
    ]
    if is_object_list(blocks):
        dims.extend(None for block in blocks if _block_has_image_url(block))
    if len(dims) != len(images) or not any(entry is not None for entry in dims):
        return None
    return dims


def _image_urls(row: SentRow) -> list[str]:
    payload = row.payload or {}
    urls: list[str] = []
    uploads = payload.get("image_uploads")
    for raw in uploads if is_object_list(uploads) else []:
        if not is_object_dict(raw):
            continue
        batch, ordinal = raw.get("batch_id"), raw.get("ordinal")
        if isinstance(batch, str) and len(batch) == _BATCH_ID_LENGTH and isinstance(ordinal, int):
            urls.append(f"/api/agents/{row.agent_id}/uploads/{batch}/{ordinal}")
    blocks = payload.get("content_blocks")
    for block in blocks if is_object_list(blocks) else []:
        if is_object_dict(block) and block.get("type") == "image_url":
            image = block.get("image_url")
            url = image.get("url") if is_object_dict(image) else None
            if isinstance(url, str):
                urls.append(url)
    return urls


def inbound(row_id: int, text: str = "hello") -> TimelineItem:
    return TimelineItem(
        item_id="pending",
        kind="inbound_chat",
        source="user",
        payload=text,
        inbound_id=row_id,
        created_at="2026-01-01T00:00:00+00:00",
    )


def fixture_text(scenario: str) -> str:
    return (FIXTURES / scenario / "main.jsonl").read_text()


# meiva:note
# The rows of a fixture with the id of each input we sent replaced by the id of an input key.
def with_wire_ids(text: str, wire_ids: Mapping[str, str]) -> str:
    for old, key in wire_ids.items():
        text = text.replace(old, key_uuid(key))
    return text


# meiva:note
# One more copy of a fixture's rows, every row and call named afresh.
def generation(text: str, index: int) -> str:
    renamed = _UUID.sub(lambda m: f"{index:08x}{m.group(2)}", text)
    return _TOOL.sub(lambda m: f"{m.group(0)}x{index}", renamed)


def write(path: Path, text: str) -> RecordFile:
    _ = path.write_text(text)
    return RecordFile(path)


def window(
    file: RecordFile,
    *,
    limit: int = 1000,
    before: int | None = None,
    sent: Mapping[str, Sequence[TimelineItem]] | None = None,
    harness: str = "claude_code",
    anchor: int | None = None,
    unread: UnreadRows | None = None,
    floor: int = 0,
    native_session: bool = False,
) -> Window:
    return read_window(
        file,
        harness=harness,
        limit=limit,
        before=before,
        anchor=anchor,
        policy=POLICY,
        render_tool=format_tool_use,
        load_sent=lambda _until, _wanted: dict(sent or {}),
        unread=unread if unread is not None else UnreadRows(),
        floor=floor,
        native_session=native_session,
    )


def rows_of(text: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in text.splitlines()]
