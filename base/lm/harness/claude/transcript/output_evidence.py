from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from stat import S_ISREG
from typing import Literal
from uuid import UUID

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.parse import ParseState, parse_row
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.session.evidence.entries import output_key
from base.lm.harness.session.evidence.model import (
    Indeterminate,
    InputAttempt,
    ReconciledInput,
    SegmentProof,
    VerifiedInputBinding,
    in_segment,
)
from base.lm.harness.session.evidence.record import (
    RecordRow,
    file_signature,
    json_object,
    jsonl_rows,
    read_record,
)
from base.lm.harness.session.transcript.entries import (
    Anomaly,
    AnyEntry,
    Compaction,
    HumanInput,
    ToolCall,
    ToolResult,
    TurnEnd,
)

# meiva:link base/lm/harness/docs/input-output-evidence.md

_ISOLATION_LATCH_TYPES = ("isolation-latch", "isolation_latch")


@dataclass(frozen=True, slots=True)
class RowRef:
    offset: int
    end: int
    uuid: str


@dataclass(frozen=True, slots=True)
class RecordSource:
    workspace: str
    path: str
    session: str
    device: int
    inode: int
    prefix_sha256: Mapping[int, str]


@dataclass(frozen=True, slots=True)
class ClaudeTurnRecord:
    reconciled: ReconciledInput
    input_row: RowRef | None
    output_row: RowRef | None
    cut_row: RowRef | None
    record_end: int
    source: RecordSource | None = None
    seal_row: RowRef | None = None


@dataclass(frozen=True, slots=True)
class _Input:
    position: int
    uuid: str
    ref: RowRef
    joined: bool
    prompt_id: str | None


@dataclass(frozen=True, slots=True)
class _Segment:
    output: str | None
    output_ref: RowRef | None
    seal: str
    seal_ref: RowRef


def inspect_claude(path: Path | None, attempt: InputAttempt, *, max_bytes: int) -> ReconciledInput:
    record = read_record(path, max_bytes=max_bytes)
    if isinstance(record, Indeterminate):
        return ReconciledInput(attempt, "unknown", record)
    return inspect_claude_rows(record.rows, attempt).reconciled


def inspect_claude_rows(
    all_rows: Sequence[RecordRow], attempt: InputAttempt, *, steered: tuple[str, ...] = ()
) -> ClaudeTurnRecord:
    rows = tuple(
        row
        for row in all_rows
        if row.fields.get("isSidechain") is not True
        or row.fields.get("type") in _ISOLATION_LATCH_TYPES
    )
    end = all_rows[-1].end if all_rows else 0
    anchor = _input(rows, attempt)
    if anchor is None:
        return ClaudeTurnRecord(
            ReconciledInput(attempt, "unknown", Indeterminate("ambiguous")), None, None, None, end
        )
    attribution = VerifiedInputBinding("provider_key", attempt.input_key, f"claude:{anchor.uuid}")
    if anchor.joined:
        joined = ReconciledInput(attempt, "in_context", Indeterminate("ambiguous"), attribution)
        return ClaudeTurnRecord(joined, anchor.ref, None, None, end)
    try:
        segment = _segment(
            rows[anchor.position + 1 :],
            anchor,
            attempt.binding.session,
            tuple(key_uuid(key) for key in steered),
        )
    except (TypeError, ValueError, OverflowError):
        unreadable = ReconciledInput(attempt, "unknown", Indeterminate("unreadable"))
        return ClaudeTurnRecord(unreadable, None, None, None, end)
    if isinstance(segment, Indeterminate):
        undecided = ReconciledInput(attempt, "in_context", segment, attribution)
        return ClaudeTurnRecord(undecided, anchor.ref, None, None, end)
    proof = SegmentProof(attempt.binding, anchor.uuid, anchor.uuid, attribution)
    reconciled = in_segment(attempt, proof, segment.output, segment.seal)
    cut = segment.seal_ref if segment.output is None else None
    return ClaudeTurnRecord(
        reconciled, anchor.ref, segment.output_ref, cut, end, seal_row=segment.seal_ref
    )


def _input(rows: Sequence[RecordRow], attempt: InputAttempt) -> _Input | None:
    wanted = key_uuid(attempt.input_key)
    found: list[_Input] = []
    for position, row in enumerate(rows):
        fields = row.fields
        if (
            fields.get("sessionId") != attempt.binding.session
            or fields.get("isSidechain") is not False
        ):
            continue
        attachment = fields.get("attachment")
        source = attachment.get("source_uuid") if is_object_dict(attachment) else None
        if wanted not in (fields.get("uuid"), source):
            continue
        _, entries = parse_row(ParseState(), fields, line=row.offset)
        uuid = fields.get("uuid")
        if (
            isinstance(uuid, str)
            and uuid
            and any(isinstance(entry, HumanInput) and entry.wire_id == wanted for entry in entries)
        ):
            prompt = fields.get("promptId")
            found.append(
                _Input(
                    position,
                    uuid,
                    _row_ref(row, uuid),
                    fields.get("type") == "attachment",
                    prompt if isinstance(prompt, str) else None,
                )
            )
    return found[0] if len(found) == 1 else None


@dataclass(slots=True)
class _ParentChain:
    tip: str
    ancestors: set[str]
    blocks: dict[str, int | None] = field(default_factory=dict)
    output: str | None = None
    seal: TurnEnd | None = None
    seal_uuid: str | None = None
    final_message: str | None = None
    output_ref: RowRef | None = None
    seal_ref: RowRef | None = None
    compacted_messages: frozenset[str] | None = None
    awaiting_compact_summary: bool = False
    calls: dict[str, str] = field(default_factory=dict[str, str])

    def advance(self, uuid: str, entries: Sequence[AnyEntry]) -> None:
        self.tip = uuid
        self.ancestors.add(uuid)
        self.calls.update({e.call_id: uuid for e in entries if isinstance(e, ToolCall)})


def _segment(
    rows: Sequence[RecordRow], anchor: _Input, session: str, steered: tuple[str, ...]
) -> _Segment | Indeterminate:
    chain = _ParentChain(anchor.uuid, {anchor.uuid})
    accepted: list[str] = []
    for position, row in enumerate(rows):
        fields = row.fields
        _, entries = parse_row(ParseState(), fields, line=row.offset)
        successor = next(
            (e for e in entries if isinstance(e, HumanInput) and not e.absorbed_report), None
        )
        if successor is not None and successor.joined_running_turn and chain.seal is None:
            key = successor.wire_id
            if key is None or steered[len(accepted) : len(accepted) + 1] != (key,):
                return Indeterminate("ambiguous")
            accepted.append(key)
        elif successor is not None:
            return _successor_segment(
                chain, anchor, rows, position, successor, session, steered, accepted
            )
        if not _observe(chain, row, entries, session):
            return Indeterminate("ambiguous")
    if chain.output is None:
        return Indeterminate("unsealed")
    return _sealed_segment(chain, steered, accepted)


def _successor_segment(
    chain: _ParentChain,
    anchor: _Input,
    rows: Sequence[RecordRow],
    position: int,
    successor: HumanInput,
    session: str,
    steered: tuple[str, ...],
    accepted: list[str],
) -> _Segment | Indeterminate:
    if not _independent_successor(
        chain, rows[position].fields, successor, anchor, session
    ) or _has_late_rows(chain, rows[position + 1 :], successor.wire_id, session):
        return Indeterminate("ambiguous")
    return _sealed_segment(chain, steered, accepted)


def _sealed_segment(
    chain: _ParentChain, steered: tuple[str, ...], accepted: list[str]
) -> _Segment | Indeterminate:
    if chain.seal is None or chain.seal_ref is None or tuple(accepted) != steered:
        return Indeterminate("unsealed")
    if chain.compacted_messages is not None and chain.output is None:
        return Indeterminate("ambiguous")
    return _Segment(chain.output, chain.output_ref, chain.seal.key, chain.seal_ref)


def _independent_successor(
    chain: _ParentChain,
    fields: Mapping[str, object],
    successor: HumanInput,
    anchor: _Input,
    session: str,
) -> bool:
    return (
        chain.seal is not None
        and fields.get("type") == "user"
        and not successor.joined_running_turn
        and (anchor.prompt_id is None or successor.turn != anchor.prompt_id)
        and successor.wire_id is not None
        and bool(successor.wire_id)
        and successor.wire_id == fields.get("uuid")
        and _extends_tip(chain, fields, session, successor.wire_id)
        and fields.get("parentUuid") == chain.tip
    )


def _has_late_rows(
    chain: _ParentChain, rows: Sequence[RecordRow], successor_uuid: str | None, session: str
) -> bool:
    for row in rows:
        fields = row.fields
        if fields.get("sessionId") != session:
            continue
        uuid, parent = fields.get("uuid"), fields.get("parentUuid")
        logical_parent = fields.get("logicalParentUuid")
        if (
            fields.get("type") == "system"
            and fields.get("subtype") == "compact_boundary"
            and isinstance(logical_parent, str)
            and logical_parent in chain.ancestors
        ):
            return True
        message_id = _assistant_message_id(fields)
        if (
            uuid == successor_uuid
            or (isinstance(uuid, str) and uuid in chain.ancestors)
            or (isinstance(parent, str) and parent in chain.ancestors)
            or (message_id is not None and message_id in chain.blocks)
        ):
            return True
    return False


def _assistant_message_id(fields: Mapping[str, object]) -> str | None:
    message = fields.get("message")
    if fields.get("type") == "assistant" and is_object_dict(message):
        identifier = message.get("id")
        if isinstance(identifier, str) and identifier:
            return identifier
    return None


def _observe(
    chain: _ParentChain, row: RecordRow, entries: Sequence[AnyEntry], session: str
) -> bool:
    fields = row.fields
    uuid = fields.get("uuid")
    if uuid is None or fields.get("type") in _ISOLATION_LATCH_TYPES:
        return _unlinked_metadata(fields, entries, session)
    if not isinstance(uuid, str) or any(isinstance(entry, Anomaly) for entry in entries):
        return False
    if not _observe_parent(chain, fields, entries, session, uuid):
        return False
    message_id = _assistant_message_id(fields)
    if chain.compacted_messages is not None and not _admitted_after_compaction(
        chain.compacted_messages, fields, entries, message_id
    ):
        return False
    if not _observe_block(chain, fields, message_id):
        return False
    chain.advance(uuid, entries)
    if _new_assistant_message_after_seal(chain, fields, message_id):
        return False
    if not _admitted_after_seal(chain, fields, entries, message_id):
        return False
    if chain.output is None and (key := output_key(entries)) is not None:
        chain.output, chain.output_ref = key, _row_ref(row, uuid)
    _observe_end(chain, row, entries, uuid, message_id)
    return True


def _unlinked_metadata(
    fields: Mapping[str, object], entries: Sequence[AnyEntry], session: str
) -> bool:
    kind = fields.get("type")
    if kind not in _ISOLATION_LATCH_TYPES:
        return not entries and fields.get("isCompactSummary") is not True
    side = fields.get("side")
    if (
        not isinstance(side, str)
        or not side
        or fields
        != {
            "type": kind,
            "sessionId": session,
            "side": side,
        }
    ):
        return False
    try:
        return str(UUID(session)) == session
    except ValueError:
        return False


def _observe_parent(
    chain: _ParentChain,
    fields: Mapping[str, object],
    entries: Sequence[AnyEntry],
    session: str,
    uuid: str,
) -> bool:
    if len(entries) == 1 and isinstance(entries[0], Compaction):
        return _open_compaction(chain, fields, session, uuid)
    if not _extends_tip(chain, fields, session, uuid) and not _answers_parallel_call(
        chain, fields, entries, session, uuid
    ):
        return False
    if fields.get("isCompactSummary") is True:
        if not chain.awaiting_compact_summary or not _compact_summary(fields, entries):
            return False
        chain.awaiting_compact_summary = False
    return not chain.awaiting_compact_summary or (
        fields.get("type") == "attachment" and not entries
    )


# Parallel tool calls are written as a chain of assistant rows, and each result files under the row
# that carried its call, so a result's parent is an earlier row of the chain rather than the tip.
def _answers_parallel_call(
    chain: _ParentChain,
    fields: Mapping[str, object],
    entries: Sequence[AnyEntry],
    session: str,
    uuid: str,
) -> bool:
    return (
        bool(entries)
        and _new_main_row(chain, fields, session, uuid)
        and all(
            isinstance(entry, ToolResult)
            and chain.calls.get(entry.call_id) == fields.get("parentUuid")
            for entry in entries
        )
    )


def _open_compaction(
    chain: _ParentChain, fields: Mapping[str, object], session: str, uuid: str
) -> bool:
    metadata = fields.get("compactMetadata")
    if not (
        chain.seal is None
        and not chain.awaiting_compact_summary
        and _new_main_row(chain, fields, session, uuid)
        and "parentUuid" in fields
        and fields["parentUuid"] is None
        and fields.get("logicalParentUuid") == chain.tip
        and is_object_dict(metadata)
        and metadata.get("trigger") == "auto"
    ):
        return False
    chain.compacted_messages = frozenset(chain.blocks)
    chain.awaiting_compact_summary = True
    return True


def _compact_summary(fields: Mapping[str, object], entries: Sequence[AnyEntry]) -> bool:
    message = fields.get("message")
    return (
        not entries
        and fields.get("type") == "user"
        and fields.get("isVisibleInTranscriptOnly") is True
        and is_object_dict(message)
        and message.get("role") == "user"
        and isinstance(content := message.get("content"), str)
        and bool(content.strip())
    )


def _admitted_after_compaction(
    compacted_messages: frozenset[str],
    fields: Mapping[str, object],
    entries: Sequence[AnyEntry],
    message_id: str | None,
) -> bool:
    if message_id is not None and message_id in compacted_messages:
        return False
    if not any(isinstance(entry, TurnEnd) for entry in entries):
        return True
    message = fields.get("message")
    return (
        is_object_dict(message)
        and message.get("role") == "assistant"
        and message.get("stop_reason") == "end_turn"
        and _closing(fields, entries, message_id) is not None
    )


def _admitted_after_seal(
    chain: _ParentChain,
    fields: Mapping[str, object],
    entries: Sequence[AnyEntry],
    message_id: str | None,
) -> bool:
    if chain.seal is None or not entries:
        return True
    return message_id == chain.final_message and _closing(fields, entries, message_id) is not None


def _closing(
    fields: Mapping[str, object], entries: Sequence[AnyEntry], message_id: str | None
) -> TurnEnd | None:
    if fields.get("isAbortedMidStream") is True or message_id is None:
        return None
    return next((entry for entry in entries if isinstance(entry, TurnEnd)), None)


def _new_assistant_message_after_seal(
    chain: _ParentChain, fields: Mapping[str, object], message_id: str | None
) -> bool:
    return (
        chain.seal is not None
        and fields.get("type") == "assistant"
        and message_id != chain.final_message
    )


def _observe_end(
    chain: _ParentChain,
    row: RecordRow,
    entries: Sequence[AnyEntry],
    uuid: str,
    message_id: str | None,
) -> None:
    if (entry := _closing(row.fields, entries, message_id)) is not None and message_id is not None:
        chain.seal, chain.seal_uuid, chain.final_message = entry, uuid, message_id
        chain.seal_ref = _row_ref(row, uuid)


def _extends_tip(
    chain: _ParentChain, fields: Mapping[str, object], session: str, uuid: str
) -> bool:
    return _new_main_row(chain, fields, session, uuid) and fields.get("parentUuid") == chain.tip


def _new_main_row(
    chain: _ParentChain, fields: Mapping[str, object], session: str, uuid: str
) -> bool:
    return (
        bool(uuid)
        and fields.get("sessionId") == session
        and fields.get("isSidechain") is False
        and uuid not in chain.ancestors
    )


def _observe_block(
    chain: _ParentChain, fields: Mapping[str, object], message_id: str | None
) -> bool:
    if message_id is None:
        return "apiBlockIndex" not in fields
    expected = chain.blocks.get(message_id, 0)
    if "apiBlockIndex" not in fields:
        if expected:
            return False
        chain.blocks[message_id] = None
        return True
    index = fields["apiBlockIndex"]
    message = fields.get("message")
    content = message.get("content") if is_object_dict(message) else None
    if (
        not isinstance(index, int)
        or isinstance(index, bool)
        or index != expected
        or not is_object_list(content)
        or len(content) != 1
    ):
        return False
    chain.blocks[message_id] = index + 1
    return True


def read_claude_turn_record(
    claude_home: Path, workspace: Path, attempt: InputAttempt, *, max_bytes: int
) -> ClaudeTurnRecord:
    opened = _open_whole(claude_home, workspace, attempt.binding.session, max_bytes)
    if isinstance(opened, Indeterminate):
        return _unread(attempt, opened)
    data, info, path = opened
    rows = jsonl_rows(data)
    if isinstance(rows, Indeterminate):
        return _unread(attempt, rows)
    judged = inspect_claude_rows(rows, attempt)
    refs = (judged.input_row, judged.output_row, judged.cut_row, judged.seal_row)
    return replace(
        judged,
        source=RecordSource(
            str(workspace),
            path,
            attempt.binding.session,
            info.st_dev,
            info.st_ino,
            {ref.end: sha256(data[: ref.end]).hexdigest() for ref in refs if ref is not None},
        ),
    )


def _record_parts(claude_home: Path, workspace: Path, session: str) -> tuple[str, tuple[str, ...]]:
    parts = project_record_path(claude_home, workspace, session).relative_to(claude_home).parts
    if len(parts) != 3 or any(part in ("", ".", "..") or "/" in part for part in parts):
        raise ValueError("The session does not name one record file")
    return os.path.realpath(claude_home), parts


def _open_record(root: str, parts: tuple[str, ...]) -> int:
    opened: list[int] = []
    try:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        opened.append(directory)
        for part in parts[:-1]:
            directory = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
            )
            opened.append(directory)
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        for descriptor in opened:
            os.close(descriptor)
    return fd


def _open_whole(
    claude_home: Path, workspace: Path, session: str, max_bytes: int
) -> tuple[bytes, os.stat_result, str] | Indeterminate:
    if max_bytes <= 0:
        return Indeterminate("over_budget")
    try:
        root, parts = _record_parts(claude_home, workspace, session)
        path = str(Path(root, *parts))
        with os.fdopen(_open_record(root, parts), "rb") as handle:
            before = os.fstat(handle.fileno())
            if not S_ISREG(before.st_mode):
                return Indeterminate("unreadable")
            if before.st_size > max_bytes:
                return Indeterminate("over_budget")
            data = handle.read(before.st_size)
            after = os.fstat(handle.fileno())
    except (OSError, ValueError):
        return Indeterminate("unreadable")
    if file_signature(before) != file_signature(after) or len(data) != before.st_size:
        return Indeterminate("source_changed")
    return data, before, path


def _unread(attempt: InputAttempt, why: Indeterminate) -> ClaudeTurnRecord:
    return ClaudeTurnRecord(ReconciledInput(attempt, "unknown", why), None, None, None, 0)


def _row_ref(row: RecordRow, uuid: str) -> RowRef:
    return RowRef(row.offset, row.end, uuid)


@dataclass(frozen=True, slots=True)
class RecordLocator:
    workspace: str
    session: str
    path: str
    device: int
    inode: int
    ref: RowRef
    prefix_sha256: str


@dataclass(frozen=True, slots=True)
class LocatedRow:
    fields: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class LocatorMiss:
    reason: Literal[
        "truncated", "replaced", "wrong_record", "unreadable", "over_budget", "source_changed"
    ]


def bind_locator(record: ClaudeTurnRecord, ref: RowRef) -> RecordLocator | None:
    source = record.source
    if source is None or ref not in (record.input_row, record.output_row, record.cut_row):
        return None
    digest = source.prefix_sha256.get(ref.end)
    if digest is None:
        return None
    return RecordLocator(
        source.workspace, source.session, source.path, source.device, source.inode, ref, digest
    )


def read_located_row(
    claude_home: Path, locator: RecordLocator, *, max_bytes: int
) -> LocatedRow | LocatorMiss:
    ref = locator.ref
    if not 0 <= ref.offset < ref.end:
        return LocatorMiss("unreadable")
    if ref.end > max_bytes:
        return LocatorMiss("over_budget")
    data = _prefix(claude_home, locator)
    if isinstance(data, LocatorMiss):
        return data
    if sha256(data).hexdigest() != locator.prefix_sha256:
        return LocatorMiss("replaced")
    if (ref.offset > 0 and data[ref.offset - 1 : ref.offset] != b"\n") or not data.endswith(b"\n"):
        return LocatorMiss("replaced")
    try:
        fields = json_object(data[ref.offset :])
    except (ValueError, RecursionError):
        return LocatorMiss("unreadable")
    if fields.get("uuid") != ref.uuid or fields.get("sessionId") != locator.session:
        return LocatorMiss("wrong_record")
    return LocatedRow(fields)


_RECORD_FLOOR_ANCHOR_BYTES = 64


@dataclass(frozen=True, slots=True)
class ClaudeRecordFloor:
    offset: int
    device: int
    inode: int
    anchor: str


def _floor_anchor(fd: int, offset: int) -> str | None:
    boundary = min(offset, _RECORD_FLOOR_ANCHOR_BYTES)
    data = os.pread(fd, boundary, offset - boundary)
    if len(data) != boundary or (offset > 0 and not data.endswith(b"\n")):
        return None
    return sha256(data).hexdigest()


def capture_claude_record_floor(
    home: Path, workspace: Path, session: str
) -> ClaudeRecordFloor | LocatorMiss:
    try:
        root, parts = _record_parts(home, workspace, session)
        with os.fdopen(_open_record(root, parts), "rb") as stream:
            fd = stream.fileno()
            opened = os.fstat(fd)
            if not S_ISREG(opened.st_mode):
                return LocatorMiss("unreadable")
            anchor = _floor_anchor(fd, opened.st_size)
            if anchor is None or file_signature(opened) != file_signature(os.fstat(fd)):
                return LocatorMiss("source_changed")
            return ClaudeRecordFloor(opened.st_size, opened.st_dev, opened.st_ino, anchor)
    except (OSError, ValueError):
        return LocatorMiss("unreadable")


def _matches_floor(fd: int, opened: os.stat_result, floor: ClaudeRecordFloor) -> bool:
    return (
        floor.offset <= opened.st_size
        and (floor.device, floor.inode) == (opened.st_dev, opened.st_ino)
        and _floor_anchor(fd, floor.offset) == floor.anchor
    )


def read_claude_record_append(
    home: Path, workspace: Path, session: str, *, floor: ClaudeRecordFloor | None, max_bytes: int
) -> bytes | LocatorMiss:
    try:
        root, parts = _record_parts(home, workspace, session)
        with os.fdopen(_open_record(root, parts), "rb") as stream:
            fd = stream.fileno()
            opened = os.fstat(fd)
            if not S_ISREG(opened.st_mode):
                return LocatorMiss("unreadable")
            if floor is not None and not _matches_floor(fd, opened, floor):
                return LocatorMiss("source_changed")
            start = floor.offset if floor is not None else 0
            extent = opened.st_size - start
            if not 0 < extent <= max_bytes:
                return LocatorMiss("over_budget" if extent > max_bytes else "unreadable")
            _ = stream.seek(start)
            data = stream.read(extent)
            if len(data) != extent or file_signature(opened) != file_signature(os.fstat(fd)):
                return LocatorMiss("source_changed")
            return data
    except (OSError, ValueError):
        return LocatorMiss("unreadable")


def inspect_claude_append(
    data: bytes, attempt: InputAttempt, *, steered: tuple[str, ...] = ()
) -> ClaudeTurnRecord:
    rows = jsonl_rows(data)
    return (
        _unread(attempt, rows)
        if isinstance(rows, Indeterminate)
        else inspect_claude_rows(rows, attempt, steered=steered)
    )


def read_record_span(
    claude_home: Path, workspace: Path, session: str, *, low: int, end: int, max_bytes: int
) -> bytes | LocatorMiss:
    if not 0 <= low < end:
        return LocatorMiss("unreadable")
    if end - low > max_bytes:
        return LocatorMiss("over_budget")
    try:
        root, parts = _record_parts(claude_home, workspace, session)
        with os.fdopen(_open_record(root, parts), "rb") as handle:
            opened = os.fstat(handle.fileno())
            if not S_ISREG(opened.st_mode):
                return LocatorMiss("unreadable")
            if opened.st_size < end:
                return LocatorMiss("truncated")
            _ = handle.seek(low)
            data = handle.read(end - low)
            closed = os.fstat(handle.fileno())
    except (OSError, ValueError):
        return LocatorMiss("unreadable")
    if len(data) != end - low or (closed.st_dev, closed.st_ino) != (opened.st_dev, opened.st_ino):
        return LocatorMiss("source_changed")
    return data


def _prefix(claude_home: Path, locator: RecordLocator) -> bytes | LocatorMiss:
    end = locator.ref.end
    try:
        root, parts = _record_parts(claude_home, Path(locator.workspace), locator.session)
        if str(Path(root, *parts)) != locator.path:
            return LocatorMiss("wrong_record")
        with os.fdopen(_open_record(root, parts), "rb") as handle:
            opened = os.fstat(handle.fileno())
            if not S_ISREG(opened.st_mode):
                return LocatorMiss("unreadable")
            if (opened.st_dev, opened.st_ino) != (locator.device, locator.inode):
                return LocatorMiss("replaced")
            if opened.st_size < end:
                return LocatorMiss("truncated")
            data = handle.read(end)
            closed = os.fstat(handle.fileno())
    except (OSError, ValueError):
        return LocatorMiss("unreadable")
    if len(data) != end or closed.st_size < end or closed.st_ino != locator.inode:
        return LocatorMiss("source_changed")
    return data
