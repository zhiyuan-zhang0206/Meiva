from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from hashlib import sha256
from pathlib import Path
from stat import S_ISREG
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.codex.transcript.output_evidence import inspect_codex_rows
from base.lm.harness.codex.transcript.window import compressed_file, session_file
from base.lm.harness.session.evidence.model import (
    ConfirmedOutput,
    Indeterminate,
    InputAttempt,
    RecordBinding,
)
from base.lm.harness.session.evidence.record import RecordRow, jsonl_rows, read_bytes
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES, decode_zstd_record

# meiva:link base/lm/harness/docs/owner-turn.md


class CodexOwnerRecordError(RuntimeError): ...


class CodexOwnerRecord(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    version: Literal[1] = 1
    session_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    turn_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    input_key: str = Field(min_length=1, max_length=256)
    end: int = Field(gt=0, le=MAX_BLOCK_BYTES)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def _plain_rollout(home: Path, session_id: str) -> Path | None:
    path = session_file({"CODEX_HOME": str(home)}, session_id)
    if path is not None and path.resolve() != path:
        raise CodexOwnerRecordError("Codex rollout is not at its canonical provider path")
    return path


def _stopped(row: RecordRow, turn_id: str) -> Mapping[str, object] | None:
    payload = row.fields.get("payload")
    if (
        row.fields.get("type") == "event_msg"
        and is_object_dict(payload)
        and payload.get("type") == "task_complete"
        and payload.get("turn_id") == payload.get("root_turn_id") == turn_id
    ):
        return payload
    return None


def _rows(data: bytes) -> tuple[RecordRow, ...]:
    rows = jsonl_rows(data)
    if isinstance(rows, Indeterminate) or not rows:
        raise CodexOwnerRecordError("Codex rollout has no complete record")
    return rows


def _verify(rows: Sequence[RecordRow], session_id: str, turn_id: str, input_key: str) -> None:
    attempt = InputAttempt(RecordBinding(session_id, session_id, 1), input_key, input_key)
    reconciled = inspect_codex_rows(rows, attempt)
    if (
        not isinstance(reconciled.output, ConfirmedOutput)
        or reconciled.output.segment.segment_id != turn_id
    ):
        raise CodexOwnerRecordError(
            "Codex rollout cannot prove the submitted input and stopped turn"
        )


def prove_codex_owner_turn(
    home: Path, session_id: str, turn_id: str, input_key: str
) -> CodexOwnerRecord:
    path = _plain_rollout(home, session_id)
    if path is None:
        raise CodexOwnerRecordError("Codex rollout is missing after turn completion")
    data = read_bytes(path, MAX_BLOCK_BYTES)
    if isinstance(data, Indeterminate):
        raise CodexOwnerRecordError(f"Codex rollout read failed: {data.reason}")
    rows = _rows(data)
    stops = [index for index, row in enumerate(rows) if _stopped(row, turn_id) is not None]
    if len(stops) != 1:
        raise CodexOwnerRecordError("Codex rollout has no unique stop for the submitted turn")
    _verify(rows, session_id, turn_id, input_key)
    end = rows[stops[0]].end
    return CodexOwnerRecord(
        session_id=session_id,
        turn_id=turn_id,
        input_key=input_key,
        end=end,
        digest=sha256(data[:end]).hexdigest(),
    )


def _prefix(home: Path, evidence: CodexOwnerRecord) -> bytes:
    if (path := _plain_rollout(home, evidence.session_id)) is not None:
        with path.open("rb") as stream:
            if not S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise CodexOwnerRecordError("Codex rollout is not a regular file")
            return stream.read(evidence.end)
    path = compressed_file({"CODEX_HOME": str(home)}, evidence.session_id)
    if path is None or path.resolve() != path:
        raise CodexOwnerRecordError("Codex rollout is missing from its provider home")
    data = read_bytes(path, MAX_BLOCK_BYTES)
    if isinstance(data, Indeterminate):
        raise CodexOwnerRecordError(f"Codex compressed rollout read failed: {data.reason}")
    return decode_zstd_record(data, MAX_BLOCK_BYTES)[: evidence.end]


def read_codex_owner_reply(home: Path, evidence: CodexOwnerRecord) -> str:
    data = _prefix(home, evidence)
    if len(data) != evidence.end or sha256(data).hexdigest() != evidence.digest:
        raise CodexOwnerRecordError("Codex reply record no longer matches its sealed prefix")
    rows = _rows(data)
    _verify(rows, evidence.session_id, evidence.turn_id, evidence.input_key)
    stop = _stopped(rows[-1], evidence.turn_id)
    if stop is None:
        raise CodexOwnerRecordError("Codex rollout has an unexpected closing row")
    reply = stop.get("last_agent_message")
    if reply is None:
        return ""
    if not isinstance(reply, str):
        raise CodexOwnerRecordError("Codex closing row has an invalid reply body")
    return reply
