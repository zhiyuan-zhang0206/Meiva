from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from base.host.boundary.json_values import is_object_dict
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
from base.lm.harness.session.evidence.record import RecordRow, read_record
from base.lm.harness.session.transcript.entries import Anomaly, AnyEntry, HumanInput, TurnEnd

# meiva:link base/lm/harness/docs/input-output-evidence.md


@dataclass(frozen=True, slots=True)
class _Input:
    position: int
    uuid: str
    joined: bool


@dataclass(frozen=True, slots=True)
class _Segment:
    output: str | None
    seal: str


def inspect_claude(path: Path | None, attempt: InputAttempt, *, max_bytes: int) -> ReconciledInput:
    record = read_record(path, max_bytes=max_bytes)
    if isinstance(record, Indeterminate):
        return ReconciledInput(attempt, "unknown", record)
    rows = tuple(row for row in record.rows if row.fields.get("isSidechain") is not True)
    anchor = _input(rows, attempt)
    if anchor is None:
        return ReconciledInput(attempt, "unknown", Indeterminate("ambiguous"))
    attribution = VerifiedInputBinding("provider_key", attempt.input_key, f"claude:{anchor.uuid}")
    if anchor.joined:
        return ReconciledInput(attempt, "in_context", Indeterminate("ambiguous"), attribution)
    try:
        segment = _segment(rows[anchor.position + 1 :], anchor.uuid, attempt.binding.session)
    except (TypeError, ValueError, OverflowError):
        return ReconciledInput(attempt, "unknown", Indeterminate("unreadable"))
    if isinstance(segment, Indeterminate):
        return ReconciledInput(attempt, "in_context", segment, attribution)
    proof = SegmentProof(attempt.binding, anchor.uuid, anchor.uuid, attribution)
    return in_segment(attempt, proof, segment.output, segment.seal)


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
            found.append(_Input(position, uuid, fields.get("type") == "attachment"))
    return found[0] if len(found) == 1 else None


@dataclass(slots=True)
class _ParentChain:
    ancestors: set[str]
    output: str | None = None
    seal: TurnEnd | None = None
    seal_uuid: str | None = None
    final_message: str | None = None


def _segment(rows: Sequence[RecordRow], anchor: str, session: str) -> _Segment | Indeterminate:
    chain = _ParentChain({anchor})
    for row in rows:
        fields = row.fields
        _, entries = parse_row(ParseState(), fields, line=row.offset)
        if any(isinstance(entry, HumanInput) for entry in entries):
            return _close_chain(chain, fields, session)
        if not _observe(chain, fields, entries, session):
            return Indeterminate("ambiguous")
    if chain.seal is not None and chain.output is not None:
        return _Segment(chain.output, chain.seal.key)
    return Indeterminate("unsealed")


def _close_chain(
    chain: _ParentChain, next_input: Mapping[str, object], session: str
) -> _Segment | Indeterminate:
    if chain.seal is None:
        return Indeterminate("ambiguous")
    if chain.output is None and (
        next_input.get("type") != "user"
        or next_input.get("sessionId") != session
        or next_input.get("isSidechain") is not False
        or next_input.get("parentUuid") != chain.seal_uuid
    ):
        return Indeterminate("ambiguous")
    return _Segment(chain.output, chain.seal.key)


def _observe(
    chain: _ParentChain, fields: Mapping[str, object], entries: Sequence[AnyEntry], session: str
) -> bool:
    uuid = fields.get("uuid")
    if not entries and uuid is None:
        return True
    if not isinstance(uuid, str) or not _belongs(fields, session, chain.ancestors, uuid):
        return False
    if any(isinstance(entry, Anomaly) for entry in entries):
        return False
    chain.ancestors.add(uuid)
    message = fields.get("message")
    message_id = message.get("id") if is_object_dict(message) else None
    if _new_assistant_message_after_seal(chain, fields, message_id):
        return False
    chain.output = chain.output or output_key(entries)
    _observe_end(chain, fields, entries, uuid, message_id)
    return True


def _new_assistant_message_after_seal(
    chain: _ParentChain, fields: Mapping[str, object], message_id: object
) -> bool:
    return (
        chain.seal is not None
        and fields.get("type") == "assistant"
        and message_id != chain.final_message
    )


def _observe_end(
    chain: _ParentChain,
    fields: Mapping[str, object],
    entries: Sequence[AnyEntry],
    uuid: str,
    message_id: object,
) -> None:
    if fields.get("isAbortedMidStream") is True or not isinstance(message_id, str):
        return
    for entry in entries:
        if isinstance(entry, TurnEnd):
            chain.seal, chain.seal_uuid, chain.final_message = entry, uuid, message_id


def _belongs(
    fields: Mapping[str, object],
    session: str,
    ancestors: set[str],
    uuid: str,
) -> bool:
    parent = fields.get("parentUuid")
    return (
        fields.get("sessionId") == session
        and fields.get("isSidechain") is False
        and uuid not in ancestors
        and isinstance(parent, str)
        and parent in ancestors
    )
