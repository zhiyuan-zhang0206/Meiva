from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.lm.harness import HarnessCause, TurnCompleted, TurnOrigin, TurnStarted
from base.lm.harness.antigravity.mapping import BackgroundNotice
from base.lm.harness.session.evidence.model import Indeterminate
from base.lm.harness.session.evidence.record import jsonl_rows
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES

from .agy_record import (
    AgyHostRecordError,
    agy_host_record_path,
    agy_row_role,
    read_agy_record_span,
)

# The turn id a result of Antigravity's own turn carries; a host turn's is `agy:<step>`.
AGY_BACKGROUND_TURN = "agy-background:"


def _omit_unset_mode(value: object) -> bool:
    return value is None


class AgyBackgroundRecord(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    version: Literal[1] = 1
    session_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    cause: Literal[HarnessCause.BACKGROUND_TASK, HarnessCause.SCHEDULED_WAKE]
    start: int = Field(ge=0)
    reply: int = Field(gt=0)
    end: int = Field(gt=0)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    reply_mode: Literal["prefix"] | None = Field(default=None, exclude_if=_omit_unset_mode)

    @property
    def turn_id(self) -> str:
        return f"{AGY_BACKGROUND_TURN}{self.start}"

    @model_validator(mode="after")
    def check_span(self) -> Self:
        if not self.start < self.reply < self.end <= self.start + MAX_BLOCK_BYTES:
            raise ValueError("Antigravity background reply is outside its sealed record span")
        return self


def prove_agy_background_reply(
    home: Path, session_id: str, started: TurnStarted, completed: TurnCompleted
) -> AgyBackgroundRecord:
    cause, start, reply = started.cause, started.record_start, started.record_reply
    if (
        started.origin != TurnOrigin.HARNESS
        or started.keys
        or cause is None
        or cause not in (HarnessCause.BACKGROUND_TASK, HarnessCause.SCHEDULED_WAKE)
        or start is None
        or reply is None
        or start < 0
    ):
        raise AgyHostRecordError("Antigravity has no attributed background notice")
    _verify_native_completion(session_id, started, completed)
    span = read_agy_record_span(
        agy_host_record_path(home, session_id), start, reply, include_last=True
    )
    notice, text = _background_body(span, reply - start)
    if (notice.cause, notice.sender, text) != (cause, started.detail, completed.text.strip()):
        raise AgyHostRecordError("Antigravity background reply disagrees with live attribution")
    return AgyBackgroundRecord(
        session_id=session_id,
        cause=cause,
        start=start,
        reply=reply,
        end=start + len(span),
        digest=sha256(span).hexdigest(),
    )


def _verify_native_completion(
    session_id: str, started: TurnStarted, completed: TurnCompleted
) -> None:
    if (
        (completed.turn_id, completed.generation, completed.session_id)
        != (started.turn_id, started.generation, session_id)
        or completed.is_error
        or completed.interrupted
        or completed.usage_uncertain
        or completed.stop_reason != "end_turn"
    ):
        raise AgyHostRecordError("Antigravity has no complete background reply")


def read_agy_background_reply(home: Path, evidence: AgyBackgroundRecord) -> str:
    path = agy_host_record_path(home, evidence.session_id)
    span = read_agy_record_span(path, evidence.start, evidence.end)
    if sha256(span).hexdigest() != evidence.digest:
        raise AgyHostRecordError("Antigravity background reply no longer matches its sealed span")
    notice, text = _background_body(span, evidence.reply - evidence.start)
    if notice.cause != evidence.cause:
        raise AgyHostRecordError("Antigravity background reply names a different notice")
    return text


def _background_body(span: bytes, reply_offset: int) -> tuple[BackgroundNotice, str]:
    rows = jsonl_rows(span)
    if isinstance(rows, Indeterminate) or len(rows) < 2 or rows[-1].offset != reply_offset:
        raise AgyHostRecordError("Antigravity background projection is incomplete")
    notice = BackgroundNotice.from_record(dict(rows[0].fields), 0)
    reply = rows[-1]
    if notice is None or agy_row_role(reply) != ("PLANNER_RESPONSE", "MODEL", "DONE"):
        raise AgyHostRecordError("Antigravity background notice or planner row is missing")
    text = reply.fields.get("content")
    if reply.fields.get("tool_calls") or not isinstance(text, str) or not text.strip():
        raise AgyHostRecordError("Antigravity background reply does not end in a completed reply")
    return notice, text.strip()
