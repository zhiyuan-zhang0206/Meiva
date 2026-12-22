"""Rendered notes that open an input."""

from pydantic import AwareDatetime

from base.api_contracts.harness.note_tag import NoteTag
from base.api_contracts.harness.version import HarnessWire


class OpeningNote(HarnessWire):
    """Rendered opening guidance and its timeline metadata."""

    text: str
    tag: NoteTag
    picked_up_at: AwareDatetime
    created_at: AwareDatetime | None
