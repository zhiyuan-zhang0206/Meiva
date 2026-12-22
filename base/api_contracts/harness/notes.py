"""Opening prompt and configured host context facts."""

from pathlib import Path
from uuid import UUID

from pydantic import AwareDatetime, Field

from base.api_contracts.harness.note_tag import NoteTag
from base.api_contracts.harness.version import HarnessWire
from base.api_contracts.runtime_event import MAX_SEQ


class AncestorFrame(HarnessWire):
    uuid: UUID
    alias: int | None = Field(default=None, gt=0, le=MAX_SEQ)
    label: str | None = None
    host: str | None = None
    depth: int = Field(ge=1)
    workspace: Path | None = None


class HostedContextFrame(HarnessWire):
    """The MMH standing-context facts the harness cannot read from the host databases."""

    shared_memory: Path
    local_host: str = Field(min_length=1)
    ancestors: tuple[AncestorFrame, ...] = ()


class OpeningNote(HarnessWire):
    """Rendered opening guidance and its timeline metadata."""

    text: str
    tag: NoteTag
    picked_up_at: AwareDatetime
    created_at: AwareDatetime | None
