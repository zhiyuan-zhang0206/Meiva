# meiva:note
# Antigravity's side of reading a harness CLI's own conversation record into the timeline: the reader
# that turns `transcript_full.jsonl` into the shared transcript entries. Pairing of calls with outputs,
# recognition of the inputs we sent and the usage tally are the shared projection's.
# meiva:link base/lm/harness/session/transcript/__init__.py
from __future__ import annotations

from base.lm.harness.antigravity.transcript.ledger import AgyLedgerTurn, agy_ledger
from base.lm.harness.antigravity.transcript.parse import (
    ParseState,
    completed_checkpoint,
    parse_row,
    parse_rows,
    wire_id,
)
from base.lm.harness.antigravity.transcript.paths import cli_record_root, record_paths

__all__ = [
    "AgyLedgerTurn",
    "ParseState",
    "agy_ledger",
    "cli_record_root",
    "completed_checkpoint",
    "parse_row",
    "parse_rows",
    "record_paths",
    "wire_id",
]
