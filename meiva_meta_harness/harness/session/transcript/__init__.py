# meiva:note
# The shared half of reading a harness CLI's own conversation record into the timeline: the entry
# vocabulary an adapter's parser produces, the one projection that turns entries into timeline drafts
# and delivery conclusions. Each adapter keeps only its parser and its way of reading its record.
# meiva:link meiva_meta_harness/harness/docs/transcript-projection.md
from __future__ import annotations

from meiva_meta_harness.harness.session.transcript.position import (
    Position,
    RawRow,
    rows_after,
    stamp_of,
)

__all__ = ["Position", "RawRow", "rows_after", "stamp_of"]
