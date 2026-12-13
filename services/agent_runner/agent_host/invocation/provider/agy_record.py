from __future__ import annotations

import os
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from stat import S_ISREG
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.lm.harness.antigravity.transcript.input_store import (
    SentInput,
    answers,
    inputs_path,
    load_ledger,
)
from base.lm.harness.antigravity.transcript.snapshot import transcript_path
from base.lm.harness.session.evidence.model import Indeterminate
from base.lm.harness.session.evidence.record import RecordRow, file_signature, jsonl_rows
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES

# meiva:link base/lm/harness/docs/owner-turn.md


class AgyOwnerRecordError(RuntimeError): ...


@dataclass(frozen=True, slots=True)
class AgyReplyWitness:
    offset: int
    text_digest: str


class AgyOwnerRecord(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    version: Literal[1] = 1
    session_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    turn_id: str = Field(pattern=r"^agy:[0-9]{1,19}$")
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def check_span(self) -> Self:
        offset = int(self.turn_id.removeprefix("agy:"))
        if not 0 < self.end - self.start <= MAX_BLOCK_BYTES or not self.start < offset < self.end:
            raise ValueError("Antigravity reply is outside its sealed record span")
        return self


def agy_owner_record_path(home: Path, session_id: str) -> Path:
    path = transcript_path(session_id, home=home)
    if path is None or path.resolve(strict=True) != path:
        raise AgyOwnerRecordError("Antigravity record is missing from its canonical provider path")
    return path


def _raw_span(path: Path, start: int, end: int | None) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(fd)
        until = opened.st_size if end is None else end
        if not S_ISREG(opened.st_mode) or not 0 < until - start <= MAX_BLOCK_BYTES:
            raise AgyOwnerRecordError("Antigravity record span is unreadable or exceeds its budget")
        if start:
            _ = stream.seek(start - 1)
            if stream.read(1) != b"\n":
                raise AgyOwnerRecordError("Antigravity record span starts inside a row")
        data = stream.read(until - start)
        if len(data) != until - start or file_signature(opened) != file_signature(os.fstat(fd)):
            raise AgyOwnerRecordError("Antigravity record changed while reading")
        return data


def _single_turn(data: bytes) -> tuple[RecordRow, RecordRow]:
    rows = jsonl_rows(data)
    if isinstance(rows, Indeterminate) or len(rows) != 2:
        raise AgyOwnerRecordError("Antigravity requires one native input and one planner row")
    return rows[0], rows[1]


def _body(prompt: RecordRow, reply: RecordRow) -> str:
    first, last = prompt.fields, reply.fields
    if (first.get("type"), first.get("source"), first.get("status")) != (
        "USER_INPUT",
        "USER_EXPLICIT",
        "DONE",
    ):
        raise AgyOwnerRecordError("Antigravity input is not a completed user record")
    if (last.get("type"), last.get("source"), last.get("status")) != (
        "PLANNER_RESPONSE",
        "MODEL",
        "DONE",
    ) or last.get("tool_calls"):
        raise AgyOwnerRecordError("Antigravity planner row is not a completed plain reply")
    position = first.get("step_index")
    text = last.get("content")
    if type(position) is not int or type(last.get("step_index")) is not int:
        raise AgyOwnerRecordError("Antigravity record has no native step numbering")
    if last["step_index"] != position + 1 or not isinstance(text, str) or not text.strip():
        raise AgyOwnerRecordError("Antigravity planner row does not close the input")
    return text.strip()


def _sent(path: Path, input_key: str) -> SentInput:
    ledger_path = inputs_path(path)
    if (
        ledger_path.resolve(strict=True) != ledger_path
        or ledger_path.stat().st_size > MAX_BLOCK_BYTES
    ):
        raise AgyOwnerRecordError("Antigravity input journal is not locally verifiable")
    ledger = load_ledger(ledger_path)
    matches = [entry for entry in ledger.sent if entry.key == input_key]
    if len(matches) != 1 or input_key in ledger.dropped:
        raise AgyOwnerRecordError("Antigravity has no unique current input journal entry")
    return matches[0]


def prove_agy_owner_turn(
    home: Path, session_id: str, input_key: str, witness: AgyReplyWitness
) -> AgyOwnerRecord:
    path = agy_owner_record_path(home, session_id)
    sent = _sent(path, input_key)
    span = _raw_span(path, sent.min_offset, None)
    prompt, reply = _single_turn(span)
    text = _body(prompt, reply)
    if not answers(prompt.fields, sent) or sent.min_offset + reply.offset != witness.offset:
        raise AgyOwnerRecordError("Antigravity record does not match the attributed ACP turn")
    if sha256(text.encode()).hexdigest() != witness.text_digest:
        raise AgyOwnerRecordError("Antigravity record does not match the completed ACP reply")
    return AgyOwnerRecord(
        session_id=session_id,
        turn_id=f"agy:{witness.offset}",
        start=sent.min_offset,
        end=sent.min_offset + len(span),
        digest=sha256(span).hexdigest(),
    )


def read_agy_owner_reply(home: Path, evidence: AgyOwnerRecord) -> str:
    span = _raw_span(agy_owner_record_path(home, evidence.session_id), evidence.start, evidence.end)
    if sha256(span).hexdigest() != evidence.digest:
        raise AgyOwnerRecordError("Antigravity reply record no longer matches its sealed span")
    prompt, reply = _single_turn(span)
    if evidence.turn_id != f"agy:{evidence.start + reply.offset}":
        raise AgyOwnerRecordError("Antigravity reply record names a different planner row")
    return _body(prompt, reply)
