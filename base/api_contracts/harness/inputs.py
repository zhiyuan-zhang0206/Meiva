"""Host input and control frames."""

from __future__ import annotations

from typing import Literal

from pydantic import AwareDatetime, Field

from base.api_contracts.harness.notes import HostedContextFrame, OpeningNote
from base.api_contracts.harness.question import OpenQuestion
from base.api_contracts.harness.version import HarnessWire
from base.api_contracts.runtime_event import MAX_SEQ


class InboundPeerFrame(HarnessWire):
    alias: int | None = Field(default=None, gt=0, le=MAX_SEQ)
    label: str | None = None
    schedule_id: str | None = None


class _Prompt(HarnessWire):
    label: str | None = None
    alias: int | None = Field(default=None, gt=0, le=MAX_SEQ)
    open_questions: tuple[OpenQuestion, ...] = ()
    hosted_context: HostedContextFrame | None = None


class InputMember(HarnessWire):
    text: str
    source: str = Field(min_length=1)
    created_at: AwareDatetime | None = None
    peer: InboundPeerFrame | None = None
    attachment_notice: str | None = None


class MeivaPrompt(_Prompt, InputMember):
    inbox_id: int = Field(gt=0, le=MAX_SEQ)
    claimed_at: AwareDatetime
    opening_notes: tuple[OpeningNote, ...] = ()
    followers: tuple[InputMember, ...] = ()


class InterruptFrame(HarnessWire):
    type: Literal["interrupt"] = "interrupt"
    turn_id: str = Field(min_length=1)


class CompactFrame(_Prompt):
    type: Literal["compact"] = "compact"
    command_id: int = Field(gt=0)
    claimed_at: AwareDatetime
