# meiva:note
# Antigravity's side of reading a harness CLI's own conversation record into the timeline: the reader
# that turns `transcript_full.jsonl` into the shared transcript entries. Pairing of calls with outputs,
# recognition of the inputs we sent and the usage tally are the shared projection's.
# meiva:link base/lm/harness/session/transcript/__init__.py
from __future__ import annotations

from base.lm.harness.antigravity.transcript.parse import ParseState, parse_row

__all__ = ["ParseState", "parse_row"]
