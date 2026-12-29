"""Project one Claude Code JSONL transcript at the External Bridge boundary."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Literal

from base.api_contracts.harness.arp.events import HarnessCause
from base.api_contracts.harness.model.reasoning_effort import EFFORT_VOCAB
from base.api_contracts.harness.values import TimelineItem
from base.api_contracts.host.transport.external_bridge import (
    MAX_BRIDGE_BACKGROUND_ITEMS,
    BridgeBackgroundItem,
    BridgeItemRef,
    BridgePayload,
    BridgeProjection,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.peer import peer_message
from base.lm.harness.claude.transcript.parse import ParseState, parse_row
from base.lm.harness.session.transcript import stamp_of
from base.lm.harness.session.transcript.drafts import DraftKind, TimelineDraft
from base.lm.harness.session.transcript.entries import (
    MAIN_RECORD,
    AgentText,
    AnyEntry,
    Failure,
    HumanInput,
    Interrupt,
    Notice,
    Reasoning,
    ToolCall,
    ToolResult,
    TurnEnd,
)
from base.lm.harness.session.transcript.projection import COMPACTION_MARKER, Projector
from base.lm.harness.session.transcript.record_file import Block, FileRow

from ..context_order import ContextOrder
from ..inline_media import ALLOWED_IMAGE_MIMES, pack_inline_refs
from .input_hold import ClaudeInputHoldBuffer, ClaudeReadyDraft, row_wire_id
from .liveness import ClaudeLivenessTracker
from .subagents import SubagentRecords
from .tail import RecordTail

_log = logging.getLogger(__name__)
BRIDGE_SENDER = "Meiva"
_MAX_PAYLOAD_BYTES = 128 * 1024
_MAX_CALL_TIMESTAMPS = 4096
_SYNTHETIC_MODEL = "<synthetic>"


def _nonempty_str(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _iso_utc(stamp: datetime | None) -> str | None:
    return stamp.astimezone(UTC).isoformat() if stamp is not None else None


def _message_id(row: FileRow | None) -> str | None:
    """The model message of a row. Claude Code writes a message as a row for each block, and the
    output of a call that has ended can stand between two of them."""
    message = None if row is None else row.row.get("message")
    return _nonempty_str(message.get("id")) if is_object_dict(message) else None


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


# What the user typed at the prompt that the CLI answers itself, so no model turn follows.
_LOCAL_OUTPUT_PREFIXES = ("<local-command-stdout>", "<local-command-stderr>", "<bash-stdout>")


def _turn_open(*, was: bool, raw: Mapping[str, object], entries: Sequence[AnyEntry]) -> bool:
    """Whether the main loop has a turn open after this row."""
    # A row the CLI only writes down, such as the notice of a stopped task, is not sent to the
    # model and opens no turn.
    if raw.get("queueTranscriptOnly") is True:
        return was
    message = raw.get("message")
    content = message.get("content") if is_object_dict(message) else None
    if isinstance(content, str) and content.startswith(_LOCAL_OUTPUT_PREFIXES):
        return False
    for entry in entries:
        if entry.record != MAIN_RECORD:
            continue
        match entry:
            case TurnEnd() | Interrupt() | Failure():
                was = False
            case AgentText() | Reasoning() | ToolCall() | ToolResult() | HumanInput() | Notice():
                was = True
            case _:
                pass
    return was


def _remember_bounded[K, V](mapping: dict[K, V], key: K, value: V, limit: int) -> None:
    mapping[key] = value
    while len(mapping) > limit:
        del mapping[next(iter(mapping))]


def _reasoning_timing(draft: TimelineDraft) -> tuple[str | None, str | None]:
    draft_stamp = stamp_of(draft.at)
    if draft.reasoning_ms is None or draft.reasoning_ms < 0 or draft_stamp is None:
        return _iso_utc(draft_stamp), None
    try:
        start = draft_stamp - timedelta(milliseconds=draft.reasoning_ms)
    except OverflowError:
        start = draft_stamp
    return _iso_utc(start), _iso_utc(draft_stamp)


@dataclass(slots=True)
class ClaudeRecord:
    """Incrementally project a Claude Code JSONL transcript into Bridge payloads."""

    path: Path
    session_id: str
    clock: Callable[[], float] | None = None
    cron_zone: tzinfo | None = None
    # The last read reached the end of the complete rows that the file then held.
    at_end: bool = field(default=False, init=False)
    _tail: RecordTail = field(init=False)
    subagents: SubagentRecords = field(init=False)
    parse_state: ParseState = field(default_factory=ParseState, init=False)
    projector: Projector = field(default_factory=Projector, init=False)
    liveness: ClaudeLivenessTracker = field(init=False)
    _held_inputs: ClaudeInputHoldBuffer = field(default_factory=ClaudeInputHoldBuffer, init=False)
    _call_started_at: dict[str, str] = field(default_factory=dict, init=False)
    _observed_wire_ids: set[str] = field(default_factory=set, init=False)
    _last_row_ts: float = field(default=0.0, init=False)
    _order: ContextOrder = field(default_factory=ContextOrder, init=False)
    last_model: str | None = field(default=None, init=False)
    last_effort: str | None = field(default=None, init=False)
    last_cwd: Path | None = field(default=None, init=False)
    # The main loop has a turn open: the model or a foreground tool call is at work.
    turn_open: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        if not self.session_id.strip():
            raise ValueError("ClaudeRecord requires a non-empty session_id")
        self.liveness = ClaudeLivenessTracker(cron_zone=self.cron_zone)
        self._tail = RecordTail(self.path)
        self.subagents = self._subagent_records()

    def _subagent_records(self) -> SubagentRecords:
        directory = self.path.parent / self.session_id / "subagents"
        return SubagentRecords(directory, cron_zone=self.cron_zone)

    @property
    def offset(self) -> int:
        return self._tail.offset

    def has_commands(self) -> bool:
        """Whether the session or a sub-agent of it started a background command."""
        return self.liveness.has_commands() or self.subagents.has_commands()

    def reset(self) -> None:
        self._tail.reset()
        self.subagents = self._subagent_records()
        self.parse_state = ParseState()
        self.projector = Projector()
        self.liveness.clear()
        self._held_inputs.clear()
        self._call_started_at.clear()
        self._observed_wire_ids.clear()
        self._last_row_ts = 0.0
        self._order = ContextOrder()
        self.last_model = None
        self.last_effort = None
        self.last_cwd = None
        self.turn_open = False

    def has_input(self, operation_id: str) -> bool:
        """Whether a row read so far carries the message sent under `operation_id`."""
        return key_uuid(operation_id) in self._observed_wire_ids

    def background_items(
        self,
        *,
        session_active: bool,
        running_commands: frozenset[str],
        agents_since: float | None,
    ) -> tuple[BridgeBackgroundItem, ...]:
        """The background work of the session and, at every depth, of its sub-agents.

        Nothing runs or fires without the session process, so an unowned session on disk
        reports no items. A command runs while `running_commands` holds its id. Sub-agents,
        monitors and wakeups live inside the session process, so the records decide, and one
        silent since before `agents_since`, when the oldest owning process began, ended with an
        earlier process. A resume restores session crons, so only their own end removes them.
        """
        if not session_active:
            return ()
        now = self.clock() if self.clock is not None else self._last_row_ts
        items = [
            *self.liveness.command_items(running_commands, parent_id=None),
            *self.subagents.items(
                self.liveness, running_commands=running_commands, since=agents_since, now=now
            ),
            *self.liveness.monitor_items(
                now, agents_since, self.subagents.endings(self.liveness), parent_id=None
            ),
            *self.liveness.schedule_items(now, agents_since, parent_id=None),
        ]
        return tuple(items[:MAX_BRIDGE_BACKGROUND_ITEMS])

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

    def _observe_model(self, raw: Mapping[str, object]) -> None:
        if raw.get("type") != "assistant" or raw.get("isApiErrorMessage") is True:
            return
        message = raw.get("message")
        if not is_object_dict(message) or message.get("model") == _SYNTHETIC_MODEL:
            return
        model = _nonempty_str(message.get("model")) or _nonempty_str(raw.get("requestedModel"))
        if model is not None:
            self.last_model = model
        raw_effort = (
            raw.get("perTurnEffort") if raw.get("perTurnEffort") is not None else raw.get("effort")
        )
        if raw_effort is not None:
            effort = _nonempty_str(raw_effort)
            # The Host takes no other level, and a newer CLI may write one.
            self.last_effort = effort if effort in EFFORT_VOCAB else None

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

    def _render_item(self, ready: ClaudeReadyDraft) -> BridgeProjection:
        draft = ready.draft
        item_id = f"h{draft.order.seq}.{draft.order.sub}.{draft.slot}"
        note_type, note_harness, source = _note_metadata(draft)
        if draft.kind is DraftKind.USER_MESSAGE:
            source = "native"
        payload = _payload(draft)
        started_at, ended_at = self._work_timing(draft)
        images, image_dimensions = (
            pack_inline_refs(_user_image_refs(ready.source_row), text_bytes=len(payload.encode()))
            if draft.kind is DraftKind.USER_MESSAGE
            else (None, None)
        )
        turn_id = draft.turn or "native-initial"
        place = self._order.draft(
            BridgeItemRef(provider_turn_id=turn_id, provider_item_id=item_id),
            draft,
            message=_message_id(ready.source_row),
        )
        return BridgeProjection(
            provider_turn_id=turn_id,
            provider_item_id=item_id,
            follows=place.follows,
            output_of=place.output_of,
            input_key=ready.input_key if draft.kind is DraftKind.USER_MESSAGE else None,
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

    def _process_block(self, block: Block, *, release_held: bool) -> list[BridgePayload]:
        entries: list[AnyEntry] = []
        for row in block.rows:
            raw = row.row
            # A row without a stamp happened after the last stamped one, not when it is read.
            stamp = stamp_of(raw.get("timestamp"))
            if stamp is not None:
                self._last_row_ts = max(self._last_row_ts, stamp.timestamp())
            self._observe_cwd_and_wire(raw, row)
            self._observe_call_started(raw)
            self.liveness.observe_row(raw, ts=self._last_row_ts or None)
            self._observe_model(raw)
            self.parse_state, row_entries = parse_row(self.parse_state, raw, line=row.offset)
            self.turn_open = _turn_open(was=self.turn_open, raw=raw, entries=row_entries)
            entries.extend(_as_input(raw, row_entries))
        projection = self.projector.feed(entries, release_held=release_held)
        ready_items = self._held_inputs.consume_block(block, projection)
        return [self._render_item(ready) for ready in ready_items]

    def read(self) -> list[BridgePayload]:
        """The next block of complete rows. A replaced transcript is read again from the start."""
        self.at_end = False
        before = self.path.stat()
        if self._tail.replaced(before):
            self.reset()
        start = self.offset
        block = self._tail.next_block(before)
        if block is None:
            return []
        self.at_end = block.end in (start, before.st_size)
        return self._process_block(block, release_held=block.end == before.st_size)
