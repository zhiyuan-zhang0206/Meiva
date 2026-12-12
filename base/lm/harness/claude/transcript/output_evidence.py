from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Literal

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.parse import ParseState, parse_row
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
    json_object,
    read_bytes,
    read_record,
)
from base.lm.harness.session.transcript.entries import Anomaly, AnyEntry, HumanInput, TurnEnd

# meiva:link base/lm/harness/docs/input-output-evidence.md


@dataclass(frozen=True, slots=True)
class RowRef:
    offset: int
    end: int
    uuid: str


@dataclass(frozen=True, slots=True)
class ClaudeTurnRecord:
    reconciled: ReconciledInput
    input_row: RowRef | None
    output_row: RowRef | None
    cut_row: RowRef | None
    record_end: int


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
    return _judge(record.rows, attempt).reconciled


def _judge(all_rows: Sequence[RecordRow], attempt: InputAttempt) -> ClaudeTurnRecord:
    rows = tuple(row for row in all_rows if row.fields.get("isSidechain") is not True)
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
        segment = _segment(rows[anchor.position + 1 :], anchor, attempt.binding.session)
    except (TypeError, ValueError, OverflowError):
        unreadable = ReconciledInput(attempt, "unknown", Indeterminate("unreadable"))
        return ClaudeTurnRecord(unreadable, None, None, None, end)
    if isinstance(segment, Indeterminate):
        undecided = ReconciledInput(attempt, "in_context", segment, attribution)
        return ClaudeTurnRecord(undecided, anchor.ref, None, None, end)
    proof = SegmentProof(attempt.binding, anchor.uuid, anchor.uuid, attribution)
    reconciled = in_segment(attempt, proof, segment.output, segment.seal)
    cut = segment.seal_ref if segment.output is None else None
    return ClaudeTurnRecord(reconciled, anchor.ref, segment.output_ref, cut, end)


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


def _segment(rows: Sequence[RecordRow], anchor: _Input, session: str) -> _Segment | Indeterminate:
    chain = _ParentChain(anchor.uuid, {anchor.uuid})
    for position, row in enumerate(rows):
        fields = row.fields
        _, entries = parse_row(ParseState(), fields, line=row.offset)
        successor = next((entry for entry in entries if isinstance(entry, HumanInput)), None)
        if successor is not None:
            if not _independent_successor(
                chain, fields, successor, anchor, session
            ) or _has_late_rows(chain, rows[position + 1 :], successor.wire_id, session):
                return Indeterminate("ambiguous")
            break
        if not _observe(chain, row, entries, session):
            return Indeterminate("ambiguous")
    else:
        if chain.output is None:
            return Indeterminate("unsealed")
    if chain.seal is None or chain.seal_ref is None or chain.tip != chain.seal_uuid:
        return Indeterminate("unsealed")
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
        and fields.get("parentUuid") == chain.seal_uuid
    )


def _has_late_rows(
    chain: _ParentChain, rows: Sequence[RecordRow], successor_uuid: str | None, session: str
) -> bool:
    for row in rows:
        fields = row.fields
        if fields.get("sessionId") != session:
            continue
        uuid, parent = fields.get("uuid"), fields.get("parentUuid")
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
    if not entries and uuid is None:
        return True
    if not isinstance(uuid, str) or not _extends_tip(chain, fields, session, uuid):
        return False
    if any(isinstance(entry, Anomaly) for entry in entries):
        return False
    message_id = _assistant_message_id(fields)
    if not _observe_block(chain, fields, message_id):
        return False
    chain.tip = uuid
    chain.ancestors.add(uuid)
    if _new_assistant_message_after_seal(chain, fields, message_id):
        return False
    if chain.output is None and (key := output_key(entries)) is not None:
        chain.output, chain.output_ref = key, _row_ref(row, uuid)
    _observe_end(chain, row, entries, uuid, message_id)
    return True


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
    if row.fields.get("isAbortedMidStream") is True or message_id is None:
        return
    for entry in entries:
        if isinstance(entry, TurnEnd):
            chain.seal, chain.seal_uuid, chain.final_message = entry, uuid, message_id
            chain.seal_ref = _row_ref(row, uuid)


def _extends_tip(
    chain: _ParentChain, fields: Mapping[str, object], session: str, uuid: str
) -> bool:
    return (
        fields.get("sessionId") == session
        and fields.get("isSidechain") is False
        and uuid not in chain.ancestors
        and fields.get("parentUuid") == chain.tip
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
    path: Path | None, attempt: InputAttempt, *, max_bytes: int
) -> ClaudeTurnRecord:
    snapshot = read_record(path, max_bytes=max_bytes)
    if isinstance(snapshot, Indeterminate):
        return ClaudeTurnRecord(
            ReconciledInput(attempt, "unknown", snapshot), None, None, None, record_end=0
        )
    return _judge(snapshot.rows, attempt)


def _row_ref(row: RecordRow, uuid: str) -> RowRef:
    return RowRef(row.offset, row.end, uuid)


@dataclass(frozen=True, slots=True)
class RecordLocator:
    workspace: str
    session: str
    ref: RowRef
    prefix_sha256: str


@dataclass(frozen=True, slots=True)
class LocatedRow:
    fields: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class LocatorMiss:
    reason: Literal["truncated", "replaced", "wrong_record", "unreadable", "over_budget"]


def locate_row(
    path: Path, workspace: str, session: str, ref: RowRef, *, max_bytes: int
) -> RecordLocator | LocatorMiss:
    data = _prefix(path, session, ref.end, max_bytes)
    if isinstance(data, LocatorMiss):
        return data
    digest = sha256(data[: ref.end]).hexdigest()
    locator = RecordLocator(workspace, session, ref, digest)
    found = _row(data, locator)
    return locator if isinstance(found, LocatedRow) else found


def read_located_row(
    path: Path, locator: RecordLocator, *, max_bytes: int
) -> LocatedRow | LocatorMiss:
    ref = locator.ref
    data = _prefix(path, locator.session, ref.end, max_bytes)
    if isinstance(data, LocatorMiss):
        return data
    if sha256(data[: ref.end]).hexdigest() != locator.prefix_sha256:
        return LocatorMiss("replaced")
    return _row(data, locator)


def _prefix(path: Path, session: str, end: int, max_bytes: int) -> bytes | LocatorMiss:
    if path.name != f"{session}.jsonl":
        return LocatorMiss("wrong_record")
    data = read_bytes(path, max_bytes)
    if isinstance(data, Indeterminate):
        return LocatorMiss("over_budget" if data.reason == "over_budget" else "unreadable")
    return data if len(data) >= end else LocatorMiss("truncated")


def _row(data: bytes, locator: RecordLocator) -> LocatedRow | LocatorMiss:
    ref = locator.ref
    if (
        not 0 <= ref.offset < ref.end
        or (ref.offset > 0 and data[ref.offset - 1 : ref.offset] != b"\n")
        or data[ref.end - 1 : ref.end] != b"\n"
    ):
        return LocatorMiss("replaced")
    try:
        fields = json_object(data[ref.offset : ref.end])
    except (ValueError, RecursionError):
        return LocatorMiss("unreadable")
    if (
        fields.get("uuid") != ref.uuid
        or fields.get("sessionId") != locator.session
        or fields.get("cwd") != locator.workspace
    ):
        return LocatorMiss("wrong_record")
    return LocatedRow(fields)
