from __future__ import annotations

from collections.abc import Mapping, Sequence
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.output_evidence import (
    LocatorMiss,
    read_claude_turn_record,
    read_record_span,
)
from base.lm.harness.claude.transcript.parse import ParseState, parse_row
from base.lm.harness.session.evidence.model import (
    ConfirmedOutput,
    Indeterminate,
    InputAttempt,
    RecordBinding,
)
from base.lm.harness.session.evidence.record import RecordRow, jsonl_rows
from base.lm.harness.session.transcript.entries import AgentText, TurnEnd
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES

# meiva:link base/lm/harness/docs/owner-turn.md


class ClaudeOwnerRecord(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    version: Literal[1] = 1
    session_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    turn_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    stop_id: str = Field(min_length=1, max_length=256)
    end: int = Field(gt=0, le=MAX_BLOCK_BYTES)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def prove_owner_turn(
    home: Path, workspace: Path, session: str, input_key: str
) -> ClaudeOwnerRecord:
    attempt = InputAttempt(RecordBinding(session, session, 1), input_key, input_key)
    observed = read_claude_turn_record(home, workspace, attempt, max_bytes=MAX_BLOCK_BYTES)
    source, stop = observed.source, observed.seal_row
    if (
        source is None
        or stop is None
        or observed.input_row is None
        or not isinstance(observed.reconciled.output, ConfirmedOutput)
        or observed.input_row.uuid != key_uuid(input_key)
    ):
        raise RuntimeError("Claude record does not prove this turn's input and closing row")
    return ClaudeOwnerRecord(
        session_id=session,
        turn_id=observed.input_row.uuid,
        stop_id=stop.uuid,
        end=stop.end,
        digest=source.prefix_sha256[stop.end],
    )


def read_owner_reply(home: Path, workspace: Path, evidence: ClaudeOwnerRecord) -> str:
    data = read_record_span(
        home, workspace, evidence.session_id, low=0, end=evidence.end, max_bytes=MAX_BLOCK_BYTES
    )
    if isinstance(data, LocatorMiss) or sha256(data).hexdigest() != evidence.digest:
        raise RuntimeError("Claude reply record no longer matches its sealed prefix")
    rows = jsonl_rows(data)
    if isinstance(rows, Indeterminate) or not rows:
        raise RuntimeError("Claude reply record cannot be decoded")
    message_id = _stop_message(rows[-1], evidence)
    return _reply_text(rows, evidence, message_id)


def _stop_message(stop: RecordRow, evidence: ClaudeOwnerRecord) -> str:
    message = stop.fields.get("message")
    _, entries = parse_row(ParseState(), stop.fields, line=stop.offset)
    if (
        stop.fields.get("uuid") != evidence.stop_id
        or stop.fields.get("sessionId") != evidence.session_id
        or not is_object_dict(message)
        or not isinstance(message_id := message.get("id"), str)
        or not any(isinstance(entry, TurnEnd) for entry in entries)
    ):
        raise RuntimeError("Claude reply record has an unexpected closing row")
    return message_id


def _reply_text(rows: Sequence[RecordRow], evidence: ClaudeOwnerRecord, message_id: str) -> str:
    texts: list[str] = []
    seen_input = False
    for row in rows:
        fields = row.fields
        if fields.get("uuid") == evidence.turn_id:
            seen_input = (
                fields.get("type") == "user" and fields.get("sessionId") == evidence.session_id
            )
        if seen_input and _reply_row(fields, evidence.session_id, message_id):
            _, entries = parse_row(ParseState(), fields, line=row.offset)
            texts.extend(
                entry.text for entry in entries if isinstance(entry, AgentText) and entry.complete
            )
    if not seen_input:
        raise RuntimeError("Claude reply record has no matching input")
    return "\n".join(texts)


def _reply_row(fields: Mapping[str, object], session_id: str, message_id: str) -> bool:
    candidate = fields.get("message")
    return (
        fields.get("sessionId") == session_id
        and fields.get("isSidechain") is False
        and is_object_dict(candidate)
        and candidate.get("id") == message_id
    )
